from datetime import datetime
from templates.base.database_helper import db
from sqlalchemy import Column, Integer, String, Text, Boolean, DateTime, Float, ForeignKey, DECIMAL, Date, Time, Numeric, CheckConstraint
from sqlalchemy.orm import relationship, backref

# ============================================================
# ОСНОВНЫЕ МОДЕЛИ
# ============================================================

def encrypted_secret_property(storage, maximum=None):
    """Only explicitly requested secret values are decrypted; raw columns hold v2 tokens."""
    def get(instance):
        from templates.password_manager.crypto import decrypt_password
        token = getattr(instance, storage)
        return decrypt_password(token) if token is not None else None

    def set_value(instance, value):
        from templates.password_manager.crypto import encrypt_password
        if value is None or value == '':
            setattr(instance, storage, None)
            return
        value = str(value)
        if maximum is not None and len(value) > maximum:
            raise ValueError('Секрет превышает допустимую длину.')
        setattr(instance, storage, encrypt_password(value))

    return property(get, set_value)


class LoginWindow(db.Model):
    __tablename__ = 'login_windows'
    bucket = Column(String(64), primary_key=True)
    expires = Column(Integer, nullable=False, index=True)
    attempts = Column(Integer, nullable=False)


class SecuritySignal(db.Model):
    """Anonymous aggregated authentication/request rejections; no client metadata."""
    __tablename__ = 'security_signals'
    __table_args__ = (
        db.CheckConstraint("kind IN ('login_failed','auth_throttled','origin_rejected')",
                           name='ck_security_signal_kind'),
        db.CheckConstraint('count BETWEEN 1 AND 1000', name='ck_security_signal_count'),
    )
    window_start = Column(DateTime, primary_key=True)
    kind = Column(String(24), primary_key=True)
    count = Column(Integer, nullable=False)


class LoginSession(db.Model):
    __tablename__ = 'login_sessions'
    token_hash = Column(String(64), primary_key=True)
    user_id = Column(Integer, ForeignKey('users.id', ondelete='CASCADE'), nullable=False, index=True)
    expires_at = Column(DateTime, nullable=False, index=True)


class MfaCredential(db.Model):
    __tablename__ = 'mfa_credentials'
    user_id = Column(Integer, ForeignKey('users.id', ondelete='CASCADE'), primary_key=True)
    secret_encrypted = Column(Text, nullable=False)
    last_counter = Column(db.BigInteger, nullable=False)
    enabled_at = Column(DateTime, nullable=False)


class MfaRecoveryCode(db.Model):
    __tablename__ = 'mfa_recovery_codes'
    user_id = Column(Integer, ForeignKey('mfa_credentials.user_id', ondelete='CASCADE'), primary_key=True)
    digest = Column(String(64), primary_key=True)


class MfaChallenge(db.Model):
    __tablename__ = 'mfa_challenges'
    token_hash = Column(String(64), primary_key=True)
    user_id = Column(Integer, ForeignKey('users.id', ondelete='CASCADE'), nullable=False, index=True)
    purpose = Column(String(12), nullable=False)
    credential_stamp = Column(String(64), nullable=False)
    expires_at = Column(DateTime, nullable=False, index=True)
    attempts = Column(Integer, nullable=False, default=0)
    # Enrollment secrets are encrypted even in the short-lived challenge.
    secret_encrypted = Column(Text)


class InternalExpense(db.Model):
    __tablename__ = 'internal_expenses'
    __table_args__ = (db.Index('ix_internal_expenses_org_month', 'organization_id', 'month'),)
    id = Column(Integer, primary_key=True)
    organization_id = Column(Integer, ForeignKey('organizations.id'), nullable=False)
    month = Column(Date, nullable=False)
    category = Column(String(20), nullable=False)
    amount_kopecks = Column(db.BigInteger, nullable=False)
    description = Column(String(250), nullable=False)
    created_by = Column(Integer, nullable=False)  # historical ID survives account deletion
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    request_key = Column(String(36), nullable=False, unique=True)
    reversal_of = Column(Integer, ForeignKey('internal_expenses.id'), unique=True)


class ITBudgetRevision(db.Model):
    """Append-only monthly spending limits; a zero limit is distinct from no limit."""
    __tablename__ = 'it_budget_revisions'
    __table_args__ = (
        db.UniqueConstraint('organization_id', 'month', 'category', 'version', name='uq_it_budget_revision'),
        db.CheckConstraint('limit_kopecks >= 0 AND version >= 1', name='ck_it_budget_limit'),
        db.CheckConstraint("category IN ('telecom', 'software', 'hardware')", name='ck_it_budget_category'),
    )
    id = Column(Integer, primary_key=True)
    organization_id = Column(Integer, ForeignKey('organizations.id'), nullable=False)
    month = Column(Date, nullable=False)
    category = Column(String(20), nullable=False)
    version = Column(Integer, nullable=False)
    limit_kopecks = Column(db.BigInteger, nullable=False)
    reason = Column(String(250), nullable=False)
    actor_id = Column(Integer, nullable=False)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)


class ITPurchase(db.Model):
    __tablename__ = 'it_purchases'
    __table_args__ = (
        db.Index('ix_it_purchase_org_month_status', 'organization_id', 'month', 'status'),
        db.CheckConstraint('planned_kopecks > 0 AND version >= 1', name='ck_it_purchase_amount'),
        db.CheckConstraint("category IN ('telecom', 'software', 'hardware')", name='ck_it_purchase_category'),
        db.CheckConstraint("status IN ('planned', 'approved', 'ordered', 'received', 'posted', 'cancelled')", name='ck_it_purchase_status'),
        db.CheckConstraint("(status = 'posted') = (expense_id IS NOT NULL)", name='ck_it_purchase_expense'),
    )
    id = Column(Integer, primary_key=True)
    organization_id = Column(Integer, ForeignKey('organizations.id'), nullable=False)
    month = Column(Date, nullable=False)
    category = Column(String(20), nullable=False)
    title = Column(String(200), nullable=False)
    supplier = Column(String(200), nullable=False, default='')
    planned_kopecks = Column(db.BigInteger, nullable=False)
    status = Column(String(16), nullable=False, default='planned')
    version = Column(Integer, nullable=False, default=1)
    request_key = Column(String(36), nullable=False, unique=True)
    expense_id = Column(Integer, ForeignKey('internal_expenses.id'), unique=True)
    created_by = Column(Integer, nullable=False)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)


class ITPurchaseEvent(db.Model):
    __tablename__ = 'it_purchase_events'
    __table_args__ = (db.UniqueConstraint('purchase_id', 'version', name='uq_it_purchase_event_version'),)
    id = Column(Integer, primary_key=True)
    purchase_id = Column(Integer, ForeignKey('it_purchases.id'), nullable=False)
    version = Column(Integer, nullable=False)
    status = Column(String(16), nullable=False)
    reason = Column(String(250), nullable=False)
    actor_id = Column(Integer, nullable=False)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)


class VaultReadEvent(db.Model):
    __tablename__ = 'vault_read_events'
    id = Column(Integer, primary_key=True)
    # Historical identifiers must survive deletion of the user or entry.
    user_id = Column(Integer, nullable=False, index=True)
    entry_id = Column(Integer, nullable=False, index=True)
    issued_at = Column(DateTime, nullable=False, default=datetime.utcnow)


class RemoteAllowedNetwork(db.Model):
    """Organization-specific remote access allowlist. Disabled rows retain policy ownership."""
    __tablename__ = 'remote_allowed_networks'
    __table_args__ = (
        db.UniqueConstraint('organization_id', 'cidr', name='uq_remote_network_org_cidr'),
        db.CheckConstraint('version >= 1', name='ck_remote_network_version'),
    )
    id = Column(Integer, primary_key=True)
    organization_id = Column(Integer, ForeignKey('organizations.id'), nullable=False, index=True)
    cidr = Column(String(49), nullable=False)
    label = Column(String(150), nullable=False, default='')
    is_active = Column(Boolean, nullable=False, default=True)
    version = Column(Integer, nullable=False, default=1)
    updated_at = Column(DateTime, nullable=False, default=datetime.utcnow)


class RemoteNetworkChange(db.Model):
    """Append-only snapshots, including the original rule after edits."""
    __tablename__ = 'remote_network_changes'
    __table_args__ = (db.Index('ix_remote_network_change_org_time', 'organization_id', 'created_at'),)
    id = Column(Integer, primary_key=True)
    organization_id = Column(Integer, nullable=False)
    rule_id = Column(Integer, nullable=False)
    actor_id = Column(Integer, nullable=False)
    actor = Column(String(100), nullable=False)
    action = Column(String(16), nullable=False)
    previous_cidr = Column(String(49))
    cidr = Column(String(49), nullable=False)
    previous_active = Column(Boolean)
    is_active = Column(Boolean, nullable=False)
    label = Column(String(150), nullable=False, default='')
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)


class RemoteAccessEvent(db.Model):
    """Append-only metadata; historical IDs deliberately survive resource deletion."""
    __tablename__ = 'remote_access_events'
    __table_args__ = (
        db.Index('ix_remote_event_org_time', 'organization_id', 'created_at', 'id'),
        db.Index('ix_remote_event_actor_time', 'actor_id', 'kind', 'created_at'),
        db.Index('ix_remote_event_profile_time', 'profile_id', 'kind', 'created_at'),
        db.CheckConstraint("kind IN ('launch', 'diagnostic')", name='ck_remote_event_kind'),
    )
    id = Column(Integer, primary_key=True)
    organization_id = Column(Integer, nullable=False)
    actor_id = Column(Integer, nullable=False)
    actor = Column(String(100), nullable=False)
    device_id = Column(Integer, nullable=False)
    device_name = Column(String(200), nullable=False)
    profile_id = Column(Integer, nullable=False)
    profile_name = Column(String(200), nullable=False)
    protocol = Column(String(3), nullable=False)
    hostname = Column(String(255), nullable=False)
    port = Column(Integer, nullable=False)
    profile_version = Column(String(64), nullable=False)
    kind = Column(String(16), nullable=False)
    outcome = Column(String(32), nullable=False)
    duration_ms = Column(Integer)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)


class User(db.Model):
    __tablename__ = 'users'
    
    id = Column(Integer, primary_key=True)
    username = Column(String(100), unique=True, nullable=False)
    password_hash = Column(String(255), nullable=False)
    email = Column(String(100))
    full_name = Column(String(200))
    last_name = Column(String(100))
    first_name = Column(String(100))
    patronymic = Column(String(100))
    avatar = Column(String(80))
    phone = Column(String(20))
    is_active = Column(Boolean, default=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    organization_id = Column(Integer, ForeignKey('organizations.id'), nullable=True, index=True)
    
    # Relationships (уже есть)
    organization = relationship('Organization', backref='users')
    shifts = relationship('Shift', backref='user', lazy=True)
    articles = relationship('Article', backref='author', lazy=True)
    notes = relationship('Note', backref='author', lazy=True)
    social_posts = relationship('SocialPost', backref='user', lazy=True)
    social_platforms = relationship('SocialPlatform', backref='user', lazy=True)
    scheduled_posts = relationship('ScheduledPost', backref='user', lazy=True)
    password_entries = relationship('PasswordEntry', backref='creator', lazy=True)
    password_history_changes = relationship('PasswordHistory', backref='changer', lazy=True)
    scan_tasks = relationship('ScanTask', backref='user', lazy=True)

    @property
    def display_name(self):
        return (self.full_name or '').strip() or self.username
    
    def get_id(self):
        return str(self.id)


class DashboardPreference(db.Model):
    """Display-only preferences; never an authorization source."""
    __tablename__ = 'dashboard_preferences'

    user_id = Column(Integer, ForeignKey('users.id', ondelete='CASCADE'), primary_key=True)
    hidden_widgets = Column(db.JSON, nullable=False, default=list)


class Device(db.Model):
    __tablename__ = 'devices'
    
    id = Column(Integer, primary_key=True)
    name = Column(String(200), nullable=False)
    model = Column(String(100))
    type = Column(String(50), nullable=False)
    serial_number = Column(String(100), unique=True)
    mac_address = Column(String(50))
    ip_address = Column(String(50))
    location = Column(String(200), nullable=False)
    status = Column(String(50), nullable=False, default='active')
    assigned_to = Column(String(200))
    specifications = Column(Text)
    created_at = Column(DateTime, default=datetime.utcnow)
    organization_id = Column(Integer, ForeignKey('organizations.id'), nullable=True, index=True)
    
    organization = relationship('Organization', backref='devices')


class DeviceMonitor(db.Model):
    __tablename__ = 'device_monitors'

    device_id = Column(Integer, ForeignKey('devices.id', ondelete='CASCADE'), primary_key=True)
    organization_id = Column(Integer, ForeignKey('organizations.id'), nullable=False, index=True)
    token_hash = Column(String(64), nullable=False, unique=True)
    timeout_minutes = Column(Integer, nullable=False)
    auto_ticket = Column(Boolean, nullable=False, default=False)
    state = Column(String(10), nullable=False, default='waiting')
    last_signal = Column(DateTime)
    deadline = Column(DateTime, index=True)


class DeviceProfile(db.Model):
    """Last agent report and bounded hardware changes, isolated by device owner."""
    __tablename__ = 'device_profiles'

    device_id = Column(Integer, ForeignKey('devices.id', ondelete='CASCADE'), primary_key=True)
    organization_id = Column(Integer, ForeignKey('organizations.id'), primary_key=True)
    received_at = Column(DateTime, nullable=False)
    low_space = Column(Boolean, nullable=False)
    data = Column(db.JSON, nullable=False)
    changes = Column(db.JSON, nullable=False, default=list)


class DeviceOutage(db.Model):
    __tablename__ = 'device_outages'
    __table_args__ = (
        db.Index('ix_device_outage_history', 'device_id', 'organization_id', 'started_at'),
        db.Index('uq_open_device_outage', 'device_id', unique=True,
                 postgresql_where=db.text('ended_at IS NULL'), sqlite_where=db.text('ended_at IS NULL')),
    )

    id = Column(Integer, primary_key=True)
    device_id = Column(Integer, ForeignKey('devices.id', ondelete='CASCADE'), nullable=False)
    organization_id = Column(Integer, ForeignKey('organizations.id'), nullable=False)
    started_at = Column(DateTime, nullable=False)
    ended_at = Column(DateTime)
    reason = Column(String(16), nullable=False)
    stopped = Column(Boolean, nullable=False, default=False)
    ticket_id = Column(Integer, ForeignKey('helpdesk_tickets.id', ondelete='SET NULL'))


class DeviceEquipment(db.Model):
    """Организация определяется устройством, секрет хранится только в хранилище."""
    __tablename__ = 'device_equipment'
    id = Column(Integer, primary_key=True)
    device_id = Column(Integer, ForeignKey('devices.id', ondelete='CASCADE'), nullable=False, index=True)
    kind = Column(String(80), nullable=False)
    name = Column(String(200), nullable=False)
    address = Column(String(255))
    port = Column(Integer)
    server_identity = Column(String(2048))
    remote_options = Column(db.JSON, nullable=True)  # Nonsecret, allowlisted profile settings.
    entry_id = Column(Integer, ForeignKey('password_entries.id', ondelete='SET NULL'), index=True)
    device = relationship('Device', backref=backref('equipment', cascade='all, delete-orphan'))
    entry = relationship('PasswordEntry', backref='equipment_links')


class Provider(db.Model):
    __tablename__ = 'providers'
    
    id = Column(Integer, primary_key=True)
    name = Column(String(200), nullable=False)
    service_type = Column(String(100), nullable=False)
    contract_number = Column(String(100))
    contract_date = Column(Date)
    ip_range = Column(String(100))
    speed = Column(String(50))
    price = Column(DECIMAL(10, 2))
    contact_person = Column(String(200))
    phone = Column(String(20))
    email = Column(String(100))
    object_location = Column(String(200), nullable=False)
    city = Column(String(100), default='Не указан')
    status = Column(String(50), nullable=False, default='Активен')
    notes = Column(Text)
    created_at = Column(DateTime, default=datetime.utcnow)
    
    # НОВЫЕ ПОЛЯ
    site = Column(String(200), nullable=True)                         # Площадка
    address = Column(String(300), nullable=True)                      # Адрес
    tm = Column(String(100), nullable=True)                           # ТМ (торговая марка)
    legal_entity_site = Column(String(200), nullable=True)            # Юр. Лицо площадка
    legal_entity_internet = Column(String(200), nullable=True)        # Юр. Лицо интернет
    payment_date = Column(Date, nullable=True)                        # Дата оплаты
    commercial_start = Column(Date, nullable=True)                    # Начало коммерческой деятельности
    lk_login = Column(String(100), nullable=True)                     # ЛК Логин
    lk_password_encrypted = Column(Text, nullable=True)               # ЛК Пароль (зашифрованный)
    lk_email = Column(String(100), nullable=True)                     # E-Mail ЛК
    
    organization_id = Column(Integer, ForeignKey('organizations.id'), nullable=True, index=True)
    organization = relationship('Organization', backref='providers')

class ProviderOutage(db.Model):
    """Manually observed circuit outage; historical organization and name snapshots."""
    __tablename__ = 'provider_outages'
    __table_args__ = (
        db.Index('uq_open_provider_outage', 'provider_id', unique=True,
                 postgresql_where=db.text('ended_at IS NULL'), sqlite_where=db.text('ended_at IS NULL')),
        db.Index('ix_provider_outage_org_time', 'organization_id', 'started_at'),
        db.CheckConstraint('ended_at IS NULL OR ended_at >= started_at', name='ck_provider_outage_interval'),
        db.CheckConstraint("cause IN ('unknown', 'provider_confirmed')", name='ck_provider_outage_cause'),
    )
    id = Column(Integer, primary_key=True)
    provider_id = Column(Integer, nullable=False)
    organization_id = Column(Integer, nullable=False)
    provider_name = Column(String(200), nullable=False)
    started_at = Column(DateTime, nullable=False)
    ended_at = Column(DateTime)
    cause = Column(String(24), nullable=False, default='unknown')
    opened_by = Column(Integer, nullable=False)
    closed_by = Column(Integer)
    request_key = Column(String(36), nullable=False, unique=True)


class ProviderOutageAutomation(db.Model):
    """Explicit, organization-bound authorization to create a ticket from confirmed evidence."""
    __tablename__ = 'provider_outage_automation'
    provider_id = Column(Integer, ForeignKey('providers.id', ondelete='CASCADE'), primary_key=True)
    organization_id = Column(Integer, nullable=False)
    actor_id = Column(Integer, nullable=False)


class ProviderOutageTicket(db.Model):
    """Durable one-ticket link; even ticket deletion must not recreate it."""
    __tablename__ = 'provider_outage_tickets'
    outage_id = Column(Integer, ForeignKey('provider_outages.id', ondelete='CASCADE'), primary_key=True)
    ticket_id = Column(Integer, ForeignKey('helpdesk_tickets.id', ondelete='SET NULL'), unique=True)


class SoftwareCube(db.Model):
    __tablename__ = 'software_cubes'
    
    id = Column(Integer, primary_key=True)
    name = Column(String(200), nullable=False)
    software_type = Column(String(100), nullable=False)
    license_type = Column(String(100), nullable=False)
    _legacy_license_key = Column("license_key", String(200))  # rollback schema only; always NULL
    license_key_encrypted = Column(Text)
    license_key = encrypted_secret_property("license_key_encrypted", 200)
    contract_number = Column(String(100))
    contract_date = Column(Date)
    price = Column(DECIMAL(10, 2))
    users_count = Column(Integer)
    support_contact = Column(String(200))
    phone = Column(String(20))
    email = Column(String(100))
    object_location = Column(String(200), nullable=False)
    city = Column(String(100), default='Не указан')
    status = Column(String(50), nullable=False, default='Активен')
    renewal_date = Column(Date)
    notes = Column(Text)
    created_at = Column(DateTime, default=datetime.utcnow)
    organization_id = Column(Integer, ForeignKey('organizations.id'), nullable=True, index=True)
    
    organization = relationship('Organization', backref='software_cubes')


class Organization(db.Model):
    __tablename__ = 'organizations'
    
    id = Column(Integer, primary_key=True)
    name = Column(String(200), nullable=False)                # краткое название
    full_name = Column(String(500))                           # полное наименование
    type = Column(String(50), default='ООО')
    
    # Реквизиты
    inn = Column(String(20))
    ogrn = Column(String(20))                                 # ОГРН
    kpp = Column(String(20))                                  # КПП
    okpo = Column(String(20))                                 # ОКПО
    okved = Column(String(100))                               # ОКВЭД
    
    # Контакты
    contact_person = Column(String(200))
    phone = Column(String(20))
    email = Column(String(100))
    website = Column(String(200))
    
    # Адреса
    address = Column(String(300))                             # юридический
    actual_address = Column(String(300))                      # фактический
    
    # Банковские реквизиты
    bank_name = Column(String(300))
    bank_bik = Column(String(20))
    bank_account = Column(String(30))
    bank_corr_account = Column(String(30))
    
    # Прочее
    notes = Column(Text)
    created_at = Column(DateTime, default=datetime.utcnow)
    parent_id = Column(Integer, ForeignKey('organizations.id'), nullable=True)
    
    # Иерархия
    parent = relationship('Organization', remote_side=[id], backref='children')
    history_entries = relationship('OrganizationHistory', backref='organization', lazy='dynamic',
                               cascade='all, delete-orphan',
                               foreign_keys='OrganizationHistory.organization_id')
    # Отношения (добавляются через backref из других моделей)
    # users, devices, providers, software_cubes, guest_wifis, todos, shifts,
    # articles, notes, network_scans, scan_tasks, checklist_tasks,
    # social_posts, scripts, wtware_configs, password_folders

class OrganizationHistory(db.Model):
    __tablename__ = 'organization_history'
    
    id = Column(Integer, primary_key=True)
    organization_id = Column(Integer, ForeignKey('organizations.id', ondelete='CASCADE'), nullable=False)
    user_id = Column(Integer, ForeignKey('users.id'), nullable=True)
    changed_at = Column(DateTime, default=datetime.utcnow)
    field_name = Column(String(100), nullable=False)
    field_label = Column(String(200))
    old_value = Column(Text)
    new_value = Column(Text)
    change_type = Column(String(20), default='update')
    
    user = relationship('User', foreign_keys=[user_id])

class Todo(db.Model):
    __tablename__ = 'todos'
    
    id = Column(Integer, primary_key=True)
    title = Column(String(200), nullable=False)
    description = Column(Text)
    status = Column(String(50), default='новая')
    priority = Column(String(50), default='средний')
    organization_id = Column(Integer, ForeignKey('organizations.id'), nullable=True, index=True)
    start_date = Column(Date)
    due_date = Column(Date)
    created_by_id = Column(Integer, ForeignKey('users.id', ondelete='SET NULL'), nullable=True, index=True)
    completed_at = Column(DateTime)
    is_completed = Column(Boolean, default=False)
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    
    organization = relationship('Organization', backref='todos')
    creator = relationship('User', foreign_keys=[created_by_id])
    comments = relationship('TodoComment', backref='task', cascade='all, delete-orphan')


class TodoComment(db.Model):
    __tablename__ = 'todo_comments'
    __table_args__ = (CheckConstraint('length(body) BETWEEN 1 AND 5000', name='ck_todo_comments_body_length'),)

    id = Column(Integer, primary_key=True)
    todo_id = Column(Integer, ForeignKey('todos.id', ondelete='CASCADE'), nullable=False, index=True)
    author_id = Column(Integer, ForeignKey('users.id', ondelete='SET NULL'), nullable=True)
    body = Column(Text, nullable=False)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    author = relationship('User')


class EmployeeStatus(db.Model):
    """Статус сотрудника на период (отпуск, командировка и т.д.)."""
    __tablename__ = 'employee_statuses'
    
    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey('users.id'), nullable=True)
    employee_name = Column(String(200), nullable=True)
    status = Column(String(50), nullable=False)   # vacation / business_trip / internship / office / field
    date_from = Column(Date, nullable=False)
    date_to = Column(Date, nullable=False)
    comment = Column(Text)
    organization_id = Column(Integer, ForeignKey('organizations.id'), nullable=True, index=True)
    created_by = Column(Integer, ForeignKey('users.id'), nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    
    user = relationship('User', foreign_keys=[user_id])
    organization = relationship('Organization')
    author = relationship('User', foreign_keys=[created_by])

class Shift(db.Model):
    __tablename__ = 'shifts'
    
    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey('users.id'), nullable=True)  # ← nullable
    employee_name = Column(String(200), nullable=True)                 # ← для сотрудников без учётки
    shift_date = Column(Date, nullable=False)
    shift_type = Column(String(50), nullable=False)
    start_time = Column(Time)
    end_time = Column(Time)
    hours = Column(Float, nullable=True)                               # ← часы смены
    notes = Column(Text)
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    
    organization_id = Column(Integer, ForeignKey('organizations.id'), nullable=True, index=True)
    organization = relationship('Organization', backref='shifts')

    pattern_id = Column(Integer, ForeignKey('work_patterns.id'), nullable=True)

class WorkPattern(db.Model):
    """Шаблон графика работы (2/2, 3/3, 5/2 и т.д.)."""
    __tablename__ = 'work_patterns'
    
    id = Column(Integer, primary_key=True)
    name = Column(String(200), nullable=False)
    description = Column(Text)
    
    # Цикл
    work_days = Column(Integer, default=2, nullable=False)
    rest_days = Column(Integer, default=2, nullable=False)
    start_date = Column(Date, nullable=False)   # дата начала отсчёта цикла
    
    # Параметры смены в рабочие дни
    shift_type = Column(String(50), default='День')
    start_time = Column(Time)
    end_time = Column(Time)
    
    # Кому применим шаблон
    user_id = Column(Integer, ForeignKey('users.id'), nullable=True)
    employee_name = Column(String(200), nullable=True)
    
    organization_id = Column(Integer, ForeignKey('organizations.id'), nullable=True, index=True)
    is_active = Column(Boolean, default=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    
    user = relationship('User', foreign_keys=[user_id])
    organization = relationship('Organization')
    generated_shifts = relationship('Shift', backref='pattern', lazy='dynamic',
                                     foreign_keys='Shift.pattern_id')
    
class Article(db.Model):
    __tablename__ = 'articles'
    
    id = Column(Integer, primary_key=True)
    title = Column(String(200), nullable=False)
    content = Column(Text, nullable=False)
    category = Column(String(100), default='Общее')
    tags = Column(String(300))
    author_id = Column(Integer, ForeignKey('users.id'), nullable=False)
    is_published = Column(Boolean, default=True)
    views = Column(Integer, default=0)
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    organization_id = Column(Integer, ForeignKey('organizations.id'), nullable=True, index=True)
    
    organization = relationship('Organization', backref='articles')
    screenshots = relationship('ArticleScreenshot', backref='article', lazy=True)
    social_posts = relationship('SocialPost', backref='article', lazy=True)


class Note(db.Model):
    __tablename__ = 'notes'
    
    id = Column(Integer, primary_key=True)
    title = Column(String(200), nullable=False)
    content = Column(Text, nullable=False)
    color = Column(String(20), default='#ffffff')
    is_pinned = Column(Boolean, default=False)
    author_id = Column(Integer, ForeignKey('users.id'), nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    organization_id = Column(Integer, ForeignKey('organizations.id'), nullable=True, index=True)
    
    organization = relationship('Organization', backref='note_entries')
    social_posts = relationship('SocialPost', backref='note', lazy=True)


class ArticleScreenshot(db.Model):
    __tablename__ = 'article_screenshots'
    
    id = Column(Integer, primary_key=True)
    article_id = Column(Integer, ForeignKey('articles.id'), nullable=False)
    filename = Column(String(200), nullable=False)
    original_filename = Column(String(200), nullable=False)
    file_size = Column(Integer)
    description = Column(Text)
    upload_order = Column(Integer, default=0)
    created_at = Column(DateTime, default=datetime.utcnow)


class GuestWifi(db.Model):
    __tablename__ = 'guest_wifi'
    
    id = Column(Integer, primary_key=True)
    city = Column(String(100), nullable=False)
    price = Column(DECIMAL(10, 2))
    organization = Column(String(200))  # название организации (текстовое поле)
    status = Column(String(50), default='Активен')
    ssid = Column(String(100))
    _legacy_password = Column("password", String(100))  # rollback schema only; always NULL
    password_encrypted = Column(Text)
    password = encrypted_secret_property("password_encrypted", 100)
    ip_range = Column(String(100))
    speed = Column(String(50))
    contract_number = Column(String(100))
    contract_date = Column(String(50))
    contact_person = Column(String(200))
    phone = Column(String(20))
    email = Column(String(100))
    installation_date = Column(String(50))
    renewal_date = Column(String(50))
    notes = Column(Text)
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    organization_id = Column(Integer, ForeignKey('organizations.id'), nullable=True, index=True)
    
    # Внимание: поле organization (текстовое) конфликтует с отношением, поэтому используем другое имя
    organization_rel = relationship('Organization', backref='guest_wifis')


class WtwareConfig(db.Model):
    __tablename__ = 'wtware_configs'
    
    id = Column(Integer, primary_key=True)
    name = Column(String(200), nullable=False)
    version = Column(String(50))
    server_ip = Column(String(50))
    server_port = Column(Integer, default=80)
    screen_width = Column(Integer, default=1024)
    screen_height = Column(Integer, default=768)
    auto_start = Column(String(100))
    network_drive = Column(String(200))
    printer_config = Column(Text)
    startup_script = Column(Text)
    shutdown_script = Column(Text)
    custom_config = Column(Text)
    status = Column(String(50), default='Активна')
    notes = Column(Text)
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    organization_id = Column(Integer, ForeignKey('organizations.id'), nullable=True, index=True)
    platform = Column(String(20), nullable=False, default='wtware')
    connection_protocol = Column(String(10), nullable=False, default='rdp')
    
    organization = relationship('Organization', backref='wtware_configs')
    deployments = relationship('WtwareDeployment', backref='config', lazy=True)
    revisions = relationship('WtwareConfigRevision', backref='config', lazy=True,
                              order_by='WtwareConfigRevision.revision.desc()',
                              cascade='all, delete-orphan')


class WtwareConfigRevision(db.Model):
    __tablename__ = 'wtware_config_revisions'
    id = Column(Integer, primary_key=True)
    config_id = Column(Integer, ForeignKey('wtware_configs.id', ondelete='CASCADE'), nullable=False, index=True)
    revision = Column(Integer, nullable=False)
    platform = Column(String(20), nullable=False)
    connection_protocol = Column(String(10), nullable=False)
    content = Column(Text, nullable=False)
    sha256 = Column(String(64), nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    created_by = Column(Integer, ForeignKey('users.id'), nullable=True)
    __table_args__ = (db.UniqueConstraint('config_id', 'revision', name='uq_wtware_config_revision'),)


class WtwareDeployment(db.Model):
    __tablename__ = 'wtware_deployments'
    
    id = Column(Integer, primary_key=True)
    config_id = Column(Integer, ForeignKey('wtware_configs.id'), nullable=False)
    device_ip = Column(String(50), nullable=False)
    status = Column(String(50), nullable=False)
    error_message = Column(Text)
    deployed_at = Column(DateTime, default=datetime.utcnow)


class Script(db.Model):
    __tablename__ = 'scripts'
    
    id = Column(Integer, primary_key=True)
    name = Column(String(200), nullable=False)
    description = Column(Text)
    filename = Column(String(200), nullable=False)
    content = Column(Text, nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    organization_id = Column(Integer, ForeignKey('organizations.id'), nullable=True, index=True)
    
    organization = relationship('Organization', backref='scripts')
    results = relationship('ScriptResult', backref='script', lazy=True)


class ScriptResult(db.Model):
    __tablename__ = 'script_results'
    
    id = Column(Integer, primary_key=True)
    script_id = Column(Integer, ForeignKey('scripts.id'))
    executed_at = Column(DateTime, default=datetime.utcnow)
    output = Column(Text)
    success = Column(Boolean)
    error_message = Column(Text)
    execution_time = Column(Float)


class NetworkScan(db.Model):
    __tablename__ = 'network_scans'
    
    id = Column(Integer, primary_key=True)
    name = Column(String(200), nullable=False)
    scan_type = Column(String(50), nullable=False)
    target_range = Column(String(200), nullable=False)
    status = Column(String(50), default='running')
    devices_found = Column(Integer, default=0)
    created_at = Column(DateTime, default=datetime.utcnow)
    completed_at = Column(DateTime)
    notes = Column(Text)
    organization_id = Column(Integer, ForeignKey('organizations.id'), nullable=True, index=True)
    
    organization = relationship('Organization', backref='network_scans')
    devices = relationship('NetworkDevice', backref='scan', lazy=True)


class NetworkGraph(db.Model):
    __tablename__ = 'network_graphs'

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(200), nullable=False)
    description = db.Column(db.Text, default='')
    organization_id = db.Column(
        db.Integer,
        db.ForeignKey('organizations.id'),
        nullable=True,
    )
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    organization = db.relationship('Organization', backref='network_graphs')
    devices = db.relationship(
        'NetworkGraphDevice',
        back_populates='graph',
        cascade='all, delete-orphan',
        lazy='dynamic',
    )


class NetworkGraphDevice(db.Model):
    __tablename__ = 'network_graph_devices'

    id = db.Column(db.Integer, primary_key=True)

    graph_id = db.Column(
        db.Integer,
        db.ForeignKey('network_graphs.id', ondelete='CASCADE'),
        nullable=False,
    )
    device_id = db.Column(
        db.Integer,
        db.ForeignKey('network_devices.id', ondelete='CASCADE'),
        nullable=False,
    )
    added_at = db.Column(db.DateTime, default=datetime.utcnow)
    position_x = db.Column(db.Float, default=0)
    position_y = db.Column(db.Float, default=0)
    comment = db.Column(db.Text, default='')

    login = db.Column(db.String(200), default='')
    password_entry_id = db.Column(db.Integer, nullable=True)
    password_encrypted = db.Column(db.Text, nullable=True)

    parent_device_id = db.Column(
        db.Integer,
        db.ForeignKey('network_graph_devices.id', ondelete='SET NULL'),
        nullable=True,
    )
    device_role = db.Column(db.String(30), default='other')
    # Legacy automatic parent links are kept, but aren't presented as confirmed topology.
    parent_confirmed = db.Column(db.Boolean, nullable=False, default=False, server_default=db.text('false'))
    inventory_device_id = db.Column(db.Integer, db.ForeignKey('devices.id', ondelete='SET NULL'), index=True)

    # graph ↔ devices
    graph = db.relationship('NetworkGraph', back_populates='devices')

    # device ↔ graph_entries  ← ИСПРАВЛЕНО: back_populates, не backref
    device = db.relationship('NetworkDevice', back_populates='graph_entries')

    # самоссылка для иерархии
    parent = db.relationship(
        'NetworkGraphDevice',
        remote_side='NetworkGraphDevice.id',
        foreign_keys='NetworkGraphDevice.parent_device_id',
        backref=db.backref('children', lazy='dynamic'),
    )

class NetworkDevice(db.Model):
    __tablename__ = 'network_devices'

    id = Column(Integer, primary_key=True)
    scan_id = Column(Integer, ForeignKey('network_scans.id'))
    ip_address = Column(String(50), nullable=False)
    mac_address = Column(String(50))
    hostname = Column(String(200))
    vendor = Column(String(200))
    os_info = Column(String(200))
    ports = Column(Text)
    status = Column(String(50), default='online')
    response_time = Column(Float)
    last_seen = Column(DateTime, default=datetime.utcnow)

    # ← back_populates + lazy='dynamic'; никакого backref'а тут быть не должно
    graph_entries = relationship(
        'NetworkGraphDevice',
        back_populates='device',
        cascade='all, delete-orphan',
        lazy='dynamic',
    )
    
class SocialPost(db.Model):
    __tablename__ = 'social_posts'
    
    id = Column(Integer, primary_key=True)
    article_id = Column(Integer, ForeignKey('articles.id'))
    note_id = Column(Integer, ForeignKey('notes.id'))
    content = Column(Text, nullable=False)
    platforms = Column(String(200), nullable=False)
    media_files = Column(Text)
    results = Column(Text)
    published_at = Column(DateTime, default=datetime.utcnow)
    scheduled_time = Column(DateTime)
    status = Column(String(50), default='draft')
    user_id = Column(Integer, ForeignKey('users.id'), nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow)
    organization_id = Column(Integer, ForeignKey('organizations.id'), nullable=True, index=True)
    
    organization = relationship('Organization', backref='social_posts')


class SocialPlatform(db.Model):
    __tablename__ = 'social_platforms'
    
    id = Column(Integer, primary_key=True)
    platform_name = Column(String(100), nullable=False)
    platform_type = Column(String(50), nullable=False)
    _legacy_api_key = Column("api_key", Text)  # rollback schema only; always NULL
    api_key_encrypted = Column(Text)
    api_key = encrypted_secret_property("api_key_encrypted")
    _legacy_api_secret = Column("api_secret", Text)  # rollback schema only; always NULL
    api_secret_encrypted = Column(Text)
    api_secret = encrypted_secret_property("api_secret_encrypted")
    _legacy_access_token = Column("access_token", Text)  # rollback schema only; always NULL
    access_token_encrypted = Column(Text)
    access_token = encrypted_secret_property("access_token_encrypted")
    _legacy_token_secret = Column("token_secret", Text)  # rollback schema only; always NULL
    token_secret_encrypted = Column(Text)
    token_secret = encrypted_secret_property("token_secret_encrypted")
    group_id = Column(String(100))
    channel_id = Column(String(100))
    is_active = Column(Boolean, default=True)
    user_id = Column(Integer, ForeignKey('users.id'), nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow)


class ScheduledPost(db.Model):
    __tablename__ = 'scheduled_posts'
    
    id = Column(Integer, primary_key=True)
    source_type = Column(String(50), nullable=False)
    source_id = Column(Integer, nullable=False)
    platforms = Column(String(200), nullable=False)
    scheduled_time = Column(DateTime, nullable=False)
    status = Column(String(50), default='scheduled')
    user_id = Column(Integer, ForeignKey('users.id'), nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow)


class Role(db.Model):
    __tablename__ = 'roles'
    
    id = Column(Integer, primary_key=True)
    name = Column(String(100), unique=True, nullable=False)
    description = Column(Text)
    created_at = Column(DateTime, default=datetime.utcnow)
    permissions = relationship('Permission', secondary='role_permissions', backref='roles')


class Permission(db.Model):
    __tablename__ = 'permissions'
    
    id = Column(Integer, primary_key=True)
    name = Column(String(100), unique=True, nullable=False)
    description = Column(Text)
    created_at = Column(DateTime, default=datetime.utcnow)


class RolePermission(db.Model):
    __tablename__ = 'role_permissions'
    
    role_id = Column(Integer, ForeignKey('roles.id'), primary_key=True)
    permission_id = Column(Integer, ForeignKey('permissions.id'), primary_key=True)
    created_at = Column(DateTime, default=datetime.utcnow)


class UserRole(db.Model):
    __tablename__ = 'roles_to_user'
    
    role_id = Column(Integer, ForeignKey('roles.id'), primary_key=True)
    user_id = Column(Integer, ForeignKey('users.id'), primary_key=True)
    created_at = Column(DateTime, default=datetime.utcnow)


class Log(db.Model):
    __tablename__ = 'logs'
    
    id = Column(Integer, primary_key=True)
    action = Column(String(200), nullable=False)
    user = Column(String(200), nullable=False)
    timestamp = Column(DateTime, default=datetime.utcnow)


# ============================================================
# МОДЕЛИ МЕНЕДЖЕРА ПАРОЛЕЙ
# ============================================================

class PasswordFolder(db.Model):
    __tablename__ = 'password_folders'
    
    id = Column(Integer, primary_key=True)
    name = Column(String(200), nullable=False)
    parent_id = Column(Integer, ForeignKey('password_folders.id'), nullable=True)
    organization_id = Column(Integer, ForeignKey('organizations.id'), nullable=True, index=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    
    parent = relationship('PasswordFolder', remote_side=[id], backref='children')
    organization = relationship('Organization', backref='password_folders')
    entries = relationship('PasswordEntry', backref='folder', lazy='dynamic')

    

class PasswordEntry(db.Model):
    __tablename__ = 'password_entries'
    
    id = Column(Integer, primary_key=True)
    folder_id = Column(Integer, ForeignKey('password_folders.id'), nullable=False)
    name = Column(String(200), nullable=False)
    username = Column(String(200))
    url = Column(String(500))
    password_encrypted = Column(Text, nullable=False)
    notes = Column(Text)
    created_by = Column(Integer, ForeignKey('users.id'), nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    
    importance = Column(String(20), default='low')
    tags = Column(String(500))
    comment = Column(Text)
    
    accesses = relationship('PasswordAccess', backref='entry', lazy='dynamic', cascade='all, delete-orphan')
    history = relationship('PasswordHistory', backref='entry', lazy='dynamic', cascade='all, delete-orphan')
    # ❌ НЕ добавляйте сюда attachments — оно уже через backref из PasswordAttachment

class PasswordAccess(db.Model):
    __tablename__ = 'password_access'
    
    id = Column(Integer, primary_key=True)
    entry_id = Column(Integer, ForeignKey('password_entries.id'), nullable=False)
    user_id = Column(Integer, ForeignKey('users.id'), nullable=False)
    can_view = Column(Boolean, default=True)
    can_edit = Column(Boolean, default=False)
    granted_at = Column(DateTime, default=datetime.utcnow)
    
    user = relationship('User', backref='password_accesses')


class PasswordHistory(db.Model):
    __tablename__ = 'password_history'
    
    id = Column(Integer, primary_key=True)
    entry_id = Column(Integer, ForeignKey('password_entries.id'), nullable=False)
    old_password_encrypted = Column(Text, nullable=False)
    changed_by = Column(Integer, ForeignKey('users.id'), nullable=False)
    changed_at = Column(DateTime, default=datetime.utcnow)

class PasswordAttachment(db.Model):
    __tablename__ = 'password_attachments'
    
    id = Column(Integer, primary_key=True)
    entry_id = Column(Integer, ForeignKey('password_entries.id'), nullable=False)
    filename = Column(String(255), nullable=False)
    file_path = Column(String(500), nullable=False)
    file_size = Column(Integer)
    uploaded_at = Column(DateTime, default=datetime.utcnow)
    
    entry = relationship('PasswordEntry', backref=backref('attachments', cascade='all, delete-orphan'))

# ============================================================
# МОДЕЛИ БЕЗОПАСНОСТИ (СКАНИРОВАНИЕ, WHITELIST, БРУТФОРС)
# ============================================================

class WhitelistNetwork(db.Model):
    __tablename__ = 'whitelist_networks'
    
    id = Column(Integer, primary_key=True)
    organization_id = Column(Integer, ForeignKey('organizations.id'), index=True)
    organization = relationship('Organization')
    network = Column(String(50), nullable=False)   # 192.168.1.0/24
    description = Column(Text)
    is_active = Column(Boolean, default=True)
    created_at = Column(DateTime, default=datetime.utcnow)


class ScanTask(db.Model):
    __tablename__ = 'scan_tasks'
    
    id = Column(Integer, primary_key=True)
    name = Column(String(200), nullable=False)
    scan_type = Column(String(50), nullable=False)  # 'port', 'vuln', 'bruteforce'
    target = Column(String(200), nullable=False)
    profile = Column(String(50), default='default')
    status = Column(String(50), default='pending')  # pending, running, completed, failed
    started_at = Column(DateTime, default=datetime.utcnow)
    completed_at = Column(DateTime)
    user_id = Column(Integer, ForeignKey('users.id'), nullable=False)
    organization_id = Column(Integer, ForeignKey('organizations.id'), nullable=True, index=True)
    password_entry_id = Column(Integer, ForeignKey('password_entries.id', ondelete='SET NULL'))
    raw_output = Column(Text)
    error_message = Column(Text)
    
    organization = relationship('Organization', backref='scan_tasks')
    port_results = relationship('PortResult', backref='task', lazy=True)
    vulnerabilities = relationship('Vulnerability', backref='task', lazy=True)
    brute_force_results = relationship('BruteForceResult', backref='task', lazy=True)


class PortResult(db.Model):
    __tablename__ = 'port_results'
    
    id = Column(Integer, primary_key=True)
    task_id = Column(Integer, ForeignKey('scan_tasks.id'), nullable=False)
    ip = Column(String(50), nullable=False)
    port = Column(Integer, nullable=False)
    protocol = Column(String(10), default='tcp')
    service = Column(String(100))
    version = Column(String(100))
    state = Column(String(20), default='open')
    extra_info = Column(Text)


class Vulnerability(db.Model):
    __tablename__ = 'vulnerabilities'
    
    id = Column(Integer, primary_key=True)
    task_id = Column(Integer, ForeignKey('scan_tasks.id'), nullable=False)
    source = Column(String(50))                    # 'nikto', 'wapiti', 'openvas'
    name = Column(String(200))
    description = Column(Text)
    cvss_score = Column(Float)
    severity = Column(String(20))                  # critical, high, medium, low
    affected_url = Column(String(500))
    remediation = Column(Text)
    extra_data = Column(Text)


class BruteForceResult(db.Model):
    __tablename__ = 'bruteforce_results'
    
    id = Column(Integer, primary_key=True)
    task_id = Column(Integer, ForeignKey('scan_tasks.id'), nullable=False)
    service = Column(String(50))
    target = Column(String(200))
    username = Column(String(100))
    _legacy_password = Column("password", String(200))  # rollback schema only; always NULL
    password_encrypted = Column(Text)
    password = encrypted_secret_property("password_encrypted", 200)
    source = Column(String(50))                   # 'hydra', 'medusa'
    timestamp = Column(DateTime, default=datetime.utcnow)


# ============================================================
# МОДЕЛИ ЧЕК-ЛИСТА
# ============================================================

class ChecklistEstimate(db.Model):
    __tablename__ = 'checklist_estimates'

    stage = Column(String(100), primary_key=True)
    source = Column(Text, nullable=False)


class ChecklistTask(db.Model):
    __tablename__ = 'checklist_tasks'
    
    id = Column(Integer, primary_key=True)
    task_number = Column(String(50))
    stage = Column(String(100), nullable=False)
    task_description = Column(Text, nullable=False)
    category = Column(String(100))
    comment = Column(Text)
    status = Column(String(50), default='Не начато')
    planned_date = Column(Date)
    actual_date = Column(Date)
    responsible = Column(String(100))
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    organization_id = Column(Integer, ForeignKey('organizations.id'), nullable=True, index=True)
    history = relationship('ChecklistHistory', back_populates='task',
                           cascade='all, delete-orphan', lazy='dynamic')
    organization = relationship('Organization', backref='checklist_tasks')


class ChecklistHistory(db.Model):
    __tablename__ = 'checklist_history'
    
    id = Column(Integer, primary_key=True)
    task_id = Column(Integer, ForeignKey('checklist_tasks.id', ondelete='CASCADE'), nullable=False)
    changed_field = Column(String(50))
    old_value = Column(Text)
    new_value = Column(Text)
    changed_by = Column(String(100))
    changed_at = Column(DateTime, default=datetime.utcnow)
    
    # relationship с каскадом
    task = relationship('ChecklistTask', back_populates='history')

class ModuleSettings(db.Model):
    __tablename__ = 'module_settings'
    
    id = Column(Integer, primary_key=True)
    module_key = Column(String(100), unique=True, nullable=False)  # например, 'social', 'security_scan'
    display_name = Column(String(200), nullable=False)             # «Соцсети», «Безопасность»
    is_enabled = Column(Boolean, default=True)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

class HelpSection(db.Model):
    __tablename__ = 'help_sections'
    
    id = Column(Integer, primary_key=True)
    key = Column(String(100), unique=True, nullable=False)      # dashboard, devices, ...
    title = Column(String(200), nullable=False)
    icon = Column(String(100), default='bi-question-circle')
    description = Column(Text)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    updated_by = Column(Integer, ForeignKey('users.id'), nullable=True)
    
    blocks = relationship('HelpBlock', backref='section', lazy='dynamic',
                          cascade='all, delete-orphan',
                          order_by='HelpBlock.order_index')
    editor = relationship('User', foreign_keys=[updated_by])


class HelpBlock(db.Model):
    __tablename__ = 'help_blocks'
    
    id = Column(Integer, primary_key=True)
    section_id = Column(Integer, ForeignKey('help_sections.id'), nullable=False)
    title = Column(String(300), nullable=False)
    content = Column(Text, nullable=False)
    order_index = Column(Integer, default=0)
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

class KKMRegistryState(db.Model):
    """Distinguish first import pending from intentionally empty registry."""
    __tablename__ = 'kkm_registry_state'
    __table_args__ = (db.CheckConstraint('id = 1', name='ck_kkm_registry_singleton'),)
    id = Column(Integer, primary_key=True, autoincrement=False)
    initialized = Column(Boolean, nullable=False, default=False, server_default=db.false())


class KKMAllowedDestination(db.Model):
    __tablename__ = 'kkm_allowed_destinations'
    __table_args__ = (
        db.UniqueConstraint('network', 'port', name='uq_kkm_destination'),
        db.CheckConstraint('port BETWEEN 1 AND 65535', name='ck_kkm_destination_port'),
    )
    id = Column(Integer, primary_key=True)
    network = Column(String(18), nullable=False)
    port = Column(Integer, nullable=False)
    legacy_http = Column(Boolean, nullable=False, default=False, server_default=db.false())
    auto_repair = Column(Boolean, nullable=False, default=False, server_default=db.false())


class KKMSecurityEvent(db.Model):
    """Security journal separate from clearable monitoring logs; never contains credentials."""
    __tablename__ = 'kkm_security_events'
    id = Column(Integer, primary_key=True)
    actor_id = Column(Integer)
    object_id = Column(String(128))
    action = Column(String(32), nullable=False)
    result = Column(String(32), nullable=False)
    destination = Column(String(128))
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow, index=True)


class KKMRegistryObject(db.Model):
    """Persistent KKM configuration. Full payload, including credentials, is encrypted."""
    __tablename__ = 'kkm_registry_objects'
    object_id = Column(String(128), primary_key=True)
    position = Column(Integer, nullable=False)
    encrypted_data = Column(Text, nullable=False)


class KKMIncidentWatch(db.Model):
    """Opt-in watch bound to one exact encrypted configuration revision and passport."""
    __tablename__ = 'kkm_incident_watches'
    object_id = Column(String(128), primary_key=True)
    organization_id = Column(Integer, nullable=False, index=True)
    site_id = Column(Integer, ForeignKey('inventory_sites.id', ondelete='CASCADE'), nullable=False)
    revision = Column(String(64), nullable=False)
    actor_id = Column(Integer, nullable=False)
    configured_at = Column(DateTime, nullable=False)
    last_finished = Column(DateTime)
    suspect_at = Column(DateTime)


class KKMIncident(db.Model):
    """Observed loss of KKM API responses, not a diagnosis of a provider or cash register."""
    __tablename__ = 'kkm_incidents'
    __table_args__ = (
        db.Index('uq_open_kkm_incident', 'object_id', unique=True,
                 postgresql_where=db.text('ended_at IS NULL'), sqlite_where=db.text('ended_at IS NULL')),
        db.Index('ix_kkm_incident_org_time', 'organization_id', 'started_at'),
        db.Index('ix_kkm_incident_history', 'object_id', 'organization_id', 'started_at'),
        db.CheckConstraint('ended_at IS NULL OR ended_at >= confirmed_at', name='ck_kkm_incident_end'),
    )
    id = Column(Integer, primary_key=True)
    object_id = Column(String(128), nullable=False)
    object_name = Column(String(200), nullable=False)
    site_id = Column(Integer, nullable=False)
    organization_id = Column(Integer, nullable=False)
    started_at = Column(DateTime, nullable=False)
    confirmed_at = Column(DateTime, nullable=False)
    ended_at = Column(DateTime)
    stopped = Column(Boolean, nullable=False, default=False, server_default=db.false())
    ticket_id = Column(Integer, ForeignKey('helpdesk_tickets.id', ondelete='SET NULL'), unique=True)


class SystemSettings(db.Model):
    __tablename__ = 'system_settings'
    
    id = Column(Integer, primary_key=True)
    key = Column(String(100), unique=True, nullable=False)
    value = Column(Text)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    updated_by = Column(Integer, ForeignKey('users.id'), nullable=True)
    
    editor = relationship('User', foreign_keys=[updated_by])

class TimeTrackingEmployee(db.Model):
    __tablename__ = 'tt_employees'
    
    id = Column(Integer, primary_key=True)
    full_name = Column(String(200), nullable=False)
    position = Column(String(100))                    # Должность
    phone = Column(String(20))
    organization_id = Column(Integer, ForeignKey('organizations.id'), nullable=True, index=True)
    site_name = Column(String(200))                   # Площадка (если отличается от организации)
    is_active = Column(Boolean, default=True)
    avatar = Column(String(300))                      # Путь к фото (опционально)
    _legacy_pin_code = Column("pin_code", String(10))  # rollback schema only; always NULL
    pin_code_encrypted = Column(Text)
    pin_code = encrypted_secret_property("pin_code_encrypted", 10)
    user_id = Column(Integer, ForeignKey('users.id'), nullable=True, unique=True, index=True)
    department_id = Column(Integer, ForeignKey('tt_departments.id'), nullable=True, index=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    
    organization = relationship('Organization', backref='tt_employees')
    department = relationship('TimeTrackingDepartment', backref='employees')
    user = relationship('User', backref=backref('employee_profile', uselist=False), foreign_keys=[user_id])
    records = relationship('TimeRecord', backref='employee', lazy='dynamic',
                           cascade='all, delete-orphan')


class TimeTrackingDepartment(db.Model):
    __tablename__ = 'tt_departments'
    __table_args__ = (db.UniqueConstraint('organization_id', 'name', name='uq_tt_departments_org_name'),)

    id = Column(Integer, primary_key=True)
    organization_id = Column(Integer, ForeignKey('organizations.id', ondelete='CASCADE'), nullable=False, index=True)
    name = Column(String(200), nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow)

    organization = relationship('Organization', backref='tt_departments')

class TimeRecord(db.Model):
    __tablename__ = 'tt_records'
    
    id = Column(Integer, primary_key=True)
    employee_id = Column(Integer, ForeignKey('tt_employees.id'), nullable=False)
    site_name = Column(String(200))                   # Снимок площадки на момент отметки
    organization_id = Column(Integer, ForeignKey('organizations.id'), nullable=True, index=True)
    work_date = Column(Date, nullable=False)          # Рабочий день
    check_in_at = Column(DateTime)                    # Время прихода
    check_in_photo = Column(String(300))              # Путь к фото прихода
    check_out_at = Column(DateTime)                   # Время ухода
    check_out_photo = Column(String(300))             # Путь к фото ухода
    status = Column(String(20), default='at_work')    # at_work, gone, absent
    comment = Column(Text)
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    
    organization = relationship('Organization', backref='tt_records')

class TimeAbsence(db.Model):
    __tablename__ = 'tt_absences'
    
    id = Column(Integer, primary_key=True)
    employee_id = Column(Integer, ForeignKey('tt_employees.id', ondelete='CASCADE'), nullable=False)
    date_from = Column(Date, nullable=False)
    date_to = Column(Date, nullable=False)
    absence_type = Column(String(20), nullable=False)   # vacation, sick, absent, business_trip, day_off
    reason = Column(Text)
    created_by = Column(Integer, ForeignKey('users.id'), nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    
    employee = relationship('TimeTrackingEmployee', backref='absences')
    author = relationship('User', foreign_keys=[created_by])


# Коды для табеля
ABSENCE_CODES = {
    'vacation': 'О',       # Очередной отпуск
    'sick': 'Б',           # Больничный
    'absent': 'Н',         # Неявка
    'business_trip': 'К',  # Командировка
    'day_off': 'В',        # Выходной (доп.)
}

ABSENCE_LABELS = {
    'vacation': 'Отпуск',
    'sick': 'Больничный',
    'absent': 'Неявка',
    'business_trip': 'Командировка',
    'day_off': 'Доп. выходной',
}

# ============================================================
# ДОКУМЕНТООБОРОТ
# ============================================================

class DocumentCategory(db.Model):
    """Категории документов (договоры, акты, приказы и т.д.)"""
    __tablename__ = 'doc_categories'
    
    id = Column(Integer, primary_key=True)
    name = Column(String(200), nullable=False)
    description = Column(Text)
    color = Column(String(20), default='#0d6efd')  # цвет бейджа
    organization_id = Column(Integer, ForeignKey('organizations.id'), nullable=True, index=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    
    organization = relationship('Organization', backref='doc_categories')
    documents = relationship('Document', backref='category', lazy='dynamic')


class Document(db.Model):
    """Документ (может иметь несколько версий)"""
    __tablename__ = 'documents'
    
    id = Column(Integer, primary_key=True)
    title = Column(String(500), nullable=False)
    description = Column(Text)
    category_id = Column(Integer, ForeignKey('doc_categories.id'), nullable=True)
    organization_id = Column(Integer, ForeignKey('organizations.id'), nullable=True, index=True)
    
    # Текущая версия (актуальный файл)
    current_version_id = Column(Integer, ForeignKey('doc_versions.id', use_alter=True, name='fk_document_current_version'), nullable=True)
    
    # Статус документа
    status = Column(String(30), default='draft')   # draft, on_approval, approved, rejected, archived
    # draft — черновик
    # on_approval — на согласовании
    # approved — согласован
    # rejected — отклонён
    # archived — в архиве
    
    # Автор
    author_id = Column(Integer, ForeignKey('users.id'), nullable=False)
    
    # Ответственный за документ (может отличаться от автора)
    responsible_id = Column(Integer, ForeignKey('users.id'), nullable=True)
    
    # Метаданные
    document_number = Column(String(100))          # Номер документа (для договоров, приказов)
    document_date = Column(Date)                   # Дата документа
    valid_until = Column(Date)                     # Действителен до
    tags = Column(String(500))                     # Теги через запятую
    
    # Приоритет
    priority = Column(String(20), default='normal')  # low, normal, high, urgent
    
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    
    author = relationship('User', foreign_keys=[author_id], backref='documents_authored')
    responsible = relationship('User', foreign_keys=[responsible_id], backref='documents_responsible')
    organization = relationship('Organization', backref='documents')
    versions = relationship('DocumentVersion', backref='document', lazy='dynamic',
                            foreign_keys='DocumentVersion.document_id',
                            cascade='all, delete-orphan')
    approval_routes = relationship('DocumentApprovalRoute', backref='document', lazy='dynamic',
                                   cascade='all, delete-orphan')
    comments = relationship('DocumentComment', backref='document', lazy='dynamic',
                            cascade='all, delete-orphan')


class DocumentVersion(db.Model):
    """Версия документа (каждый загруженный файл)"""
    __tablename__ = 'doc_versions'
    
    id = Column(Integer, primary_key=True)
    document_id = Column(Integer, ForeignKey('documents.id', ondelete='CASCADE'), nullable=False)
    version_number = Column(Integer, default=1)
    
    filename = Column(String(500), nullable=False)         # Оригинальное имя
    filepath = Column(String(500), nullable=False)         # Путь на диске
    filesize = Column(Integer)
    mime_type = Column(String(100))
    
    comment = Column(Text)                                 # Комментарий к версии (что изменилось)
    uploaded_by = Column(Integer, ForeignKey('users.id'), nullable=False)
    uploaded_at = Column(DateTime, default=datetime.utcnow)
    
    uploader = relationship('User', foreign_keys=[uploaded_by])


class DocumentApprovalRoute(db.Model):
    """Маршрут согласования документа (последовательность шагов)"""
    __tablename__ = 'doc_approval_routes'
    
    id = Column(Integer, primary_key=True)
    document_id = Column(Integer, ForeignKey('documents.id', ondelete='CASCADE'), nullable=False)
    name = Column(String(200))                    # Название маршрута (опционально)
    status = Column(String(30), default='active') # active, completed, cancelled
    created_by = Column(Integer, ForeignKey('users.id'), nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow)
    completed_at = Column(DateTime)
    
    creator = relationship('User', foreign_keys=[created_by])
    steps = relationship('DocumentApprovalStep', backref='route', lazy='dynamic',
                         order_by='DocumentApprovalStep.order_index',
                         cascade='all, delete-orphan')


class DocumentApprovalStep(db.Model):
    """Шаг согласования (один согласующий)"""
    __tablename__ = 'doc_approval_steps'
    
    id = Column(Integer, primary_key=True)
    route_id = Column(Integer, ForeignKey('doc_approval_routes.id', ondelete='CASCADE'), nullable=False)
    order_index = Column(Integer, default=0)      # Порядок шага
    approver_id = Column(Integer, ForeignKey('users.id'), nullable=False)
    
    status = Column(String(30), default='pending')  # pending, approved, rejected, skipped
    decision = Column(String(20))                    # approved, rejected
    comment = Column(Text)                           # Комментарий согласующего
    decided_at = Column(DateTime)
    created_at = Column(DateTime, default=datetime.utcnow)
    due_at = Column(DateTime)
    position = Column(String(100))
    
    approver = relationship('User', foreign_keys=[approver_id])


class DocumentRouteTemplate(db.Model):
    """Reusable organization-specific approval route based on employee positions."""
    __tablename__ = 'doc_route_templates'
    id = Column(Integer, primary_key=True)
    organization_id = Column(Integer, ForeignKey('organizations.id', ondelete='CASCADE'), nullable=False, index=True)
    name = Column(String(200), nullable=False)
    created_by = Column(Integer, ForeignKey('users.id'), nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow)
    organization = relationship('Organization')
    steps = relationship('DocumentRouteTemplateStep', backref='template', lazy='dynamic',
                         order_by='DocumentRouteTemplateStep.order_index', cascade='all, delete-orphan')


class DocumentRouteTemplateStep(db.Model):
    __tablename__ = 'doc_route_template_steps'
    id = Column(Integer, primary_key=True)
    template_id = Column(Integer, ForeignKey('doc_route_templates.id', ondelete='CASCADE'), nullable=False, index=True)
    order_index = Column(Integer, nullable=False, default=0)
    position = Column(String(100), nullable=False)
    deadline_days = Column(Integer, nullable=False, default=3)


class DocumentNotification(db.Model):
    __tablename__ = 'doc_notifications'
    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey('users.id', ondelete='CASCADE'), nullable=False, index=True)
    document_id = Column(Integer, ForeignKey('documents.id', ondelete='CASCADE'), nullable=False, index=True)
    message = Column(String(500), nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    read_at = Column(DateTime)
    user = relationship('User')
    document = relationship('Document')


class DocumentComment(db.Model):
    """Комментарий к документу"""
    __tablename__ = 'doc_comments'
    
    id = Column(Integer, primary_key=True)
    document_id = Column(Integer, ForeignKey('documents.id', ondelete='CASCADE'), nullable=False)
    user_id = Column(Integer, ForeignKey('users.id'), nullable=False)
    text = Column(Text, nullable=False)
    parent_id = Column(Integer, ForeignKey('doc_comments.id'), nullable=True)  # ответ на комментарий
    created_at = Column(DateTime, default=datetime.utcnow)
    
    user = relationship('User', foreign_keys=[user_id])
    replies = relationship('DocumentComment', backref=backref('parent', remote_side=[id]), lazy='dynamic')


class DocumentLog(db.Model):
    """Журнал действий с документом"""
    __tablename__ = 'doc_logs'
    
    id = Column(Integer, primary_key=True)
    document_id = Column(Integer, ForeignKey('documents.id', ondelete='CASCADE'), nullable=False)
    user_id = Column(Integer, ForeignKey('users.id'), nullable=True)
    action = Column(String(100), nullable=False)   # created, uploaded_version, sent_to_approval, approved, rejected, commented, archived
    details = Column(Text)
    created_at = Column(DateTime, default=datetime.utcnow)
    
    user = relationship('User', foreign_keys=[user_id])

DOC_STATUSES = {
    'draft': {'label': 'Черновик', 'color': 'secondary', 'icon': 'bi-file-earmark'},
    'on_approval': {'label': 'На согласовании', 'color': 'warning', 'icon': 'bi-hourglass-split'},
    'approved': {'label': 'Согласован', 'color': 'success', 'icon': 'bi-check-circle'},
    'rejected': {'label': 'Отклонён', 'color': 'danger', 'icon': 'bi-x-circle'},
    'archived': {'label': 'В архиве', 'color': 'dark', 'icon': 'bi-archive'},
}

DOC_PRIORITIES = {
    'low': {'label': 'Низкий', 'color': 'secondary'},
    'normal': {'label': 'Обычный', 'color': 'info'},
    'high': {'label': 'Высокий', 'color': 'warning'},
    'urgent': {'label': 'Срочный', 'color': 'danger'},
}

DOC_ACTIONS = {
    'created': 'Создан',
    'uploaded_version': 'Загружена новая версия',
    'sent_to_approval': 'Отправлен на согласование',
    'approved': 'Согласован',
    'rejected': 'Отклонён',
    'commented': 'Оставлен комментарий',
    'archived': 'Отправлен в архив',
    'updated': 'Обновлены данные',
    'route_created': 'Создан маршрут согласования',
}

class KnowledgeDiagram(db.Model):
    __tablename__ = 'knowledge_diagrams'
    
    id = Column(Integer, primary_key=True)
    title = Column(String(300), nullable=False)
    description = Column(Text)
    category = Column(String(100), default='Общее')
    data = Column(Text)                          # JSON: {"nodes": [...], "edges": [...]}
    article_id = Column(Integer, ForeignKey('articles.id', ondelete='SET NULL'), nullable=True)
    organization_id = Column(Integer, ForeignKey('organizations.id'), nullable=True)
    created_by = Column(Integer, ForeignKey('users.id'), nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    
    article = relationship('Article', backref='diagrams')
    organization = relationship('Organization')
    creator = relationship('User')


class Site(db.Model):
    """Физическая площадка внутри одной организации."""
    __tablename__ = 'inventory_sites'
    __table_args__ = (db.UniqueConstraint('organization_id', 'name', name='uq_site_org_name'),)

    id = Column(Integer, primary_key=True)
    organization_id = Column(Integer, ForeignKey('organizations.id'), nullable=False)
    name = Column(String(200), nullable=False)
    city = Column(String(100))
    address = Column(String(300))
    contact_person = Column(String(200))
    phone = Column(String(50))
    notes = Column(Text)
    archived = Column(Boolean, nullable=False, default=False, server_default=db.false())
    organization = relationship('Organization')
    tasks = relationship('Todo', secondary='site_todo', lazy='dynamic', passive_deletes=True)


# Real foreign keys remove only the link when a source record is deleted.
# KKM objects live in a separate JSON registry and have string identifiers.
SITE_LINKS = {
    key: db.Table(
        'site_' + key,
        Column('site_id', ForeignKey('inventory_sites.id', ondelete='CASCADE'), primary_key=True),
        Column('resource_id', ForeignKey(model.id, ondelete='CASCADE') if model else String(128),
               primary_key=True, index=True),
    )
    for key, model in {
        'devices': Device, 'providers': Provider, 'guest_wifi': GuestWifi,
        'cubes': SoftwareCube, 'todo': Todo, 'password_manager': PasswordEntry, 'kkm': None,
        'documents': Document,
    }.items()
}


class Ticket(db.Model):
    __tablename__ = 'helpdesk_tickets'
    __table_args__ = (
        db.Index('ix_helpdesk_queue', 'organization_id', 'status', 'updated_at'),
        db.Index('ix_helpdesk_resolution', 'organization_id', 'status', 'resolution_due_at'),
    )

    id = Column(Integer, primary_key=True)
    organization_id = Column(Integer, ForeignKey('organizations.id'), nullable=False)
    site_id = Column(Integer, ForeignKey('inventory_sites.id', ondelete='SET NULL'), index=True)
    device_id = Column(Integer, ForeignKey('devices.id', ondelete='SET NULL'), index=True)
    requester_id = Column(Integer, ForeignKey('users.id', ondelete='SET NULL'), index=True)
    assignee_id = Column(Integer, ForeignKey('users.id', ondelete='SET NULL'), index=True)
    contact = Column(String(200))
    title = Column(String(200), nullable=False)
    description = Column(Text, nullable=False)
    priority = Column(String(16), nullable=False)
    status = Column(String(16), nullable=False, default='new')
    created_at = Column(DateTime, nullable=False)
    updated_at = Column(DateTime, nullable=False)
    response_due_at = Column(DateTime, nullable=False)
    resolution_due_at = Column(DateTime)  # NULL: created before the resolution SLA was active
    first_response_at = Column(DateTime)
    resolved_at = Column(DateTime)
    closed_at = Column(DateTime)
    resolution = Column(Text)
    spent_minutes = Column(Integer, nullable=False, default=0)

    organization = relationship('Organization')
    site = relationship('Site')
    device = relationship('Device')
    requester = relationship('User', foreign_keys=[requester_id])
    assignee = relationship('User', foreign_keys=[assignee_id])


class TicketEvent(db.Model):
    __tablename__ = 'helpdesk_events'
    __table_args__ = (db.Index('uq_helpdesk_chat_request', 'chat_request_key', unique=True),)

    id = Column(Integer, primary_key=True)
    ticket_id = Column(Integer, ForeignKey('helpdesk_tickets.id', ondelete='CASCADE'), nullable=False, index=True)
    author_id = Column(Integer, ForeignKey('users.id', ondelete='SET NULL'))
    source = Column(String(24))
    chat_request_key = Column(String(36))
    created_at = Column(DateTime, nullable=False)
    changes = Column(Text)
    comment = Column(Text)
    resolution = Column(Text)
    minutes = Column(Integer, nullable=False, default=0)

    author = relationship('User')
    attachments = relationship('TicketAttachment', order_by='TicketAttachment.id', passive_deletes=True)


class TicketAttachment(db.Model):
    __tablename__ = 'helpdesk_attachments'

    id = Column(Integer, primary_key=True)
    event_id = Column(Integer, ForeignKey('helpdesk_events.id', ondelete='CASCADE'), nullable=False, index=True)
    filename = Column(String(200), nullable=False)
    storage_key = Column(String(32), nullable=False, unique=True)
    size_bytes = Column(Integer, nullable=False)


class TicketNotification(db.Model):
    __tablename__ = 'helpdesk_notifications'
    __table_args__ = (db.Index('ix_helpdesk_inbox', 'user_id', 'read_at'),)

    event_id = Column(Integer, ForeignKey('helpdesk_events.id', ondelete='CASCADE'), primary_key=True)
    user_id = Column(Integer, ForeignKey('users.id', ondelete='CASCADE'), primary_key=True)
    read_at = Column(DateTime)


class StockItem(db.Model):
    """Расходные материалы с количественным учётом по организации."""
    __tablename__ = 'warehouse_items'
    __table_args__ = (
        db.UniqueConstraint('organization_id', 'name', name='uq_warehouse_item_name'),
        db.CheckConstraint('quantity >= 0 AND minimum >= 0', name='ck_warehouse_nonnegative'),
    )

    id = Column(Integer, primary_key=True)
    organization_id = Column(Integer, ForeignKey('organizations.id'), nullable=False)
    name = Column(String(200), nullable=False)
    category = Column(String(20), nullable=False)
    unit = Column(String(20), nullable=False)
    quantity = Column(Integer, nullable=False)
    minimum = Column(Integer, nullable=False)
    organization = relationship('Organization')


class StockMovement(db.Model):
    """Одна операция по устройству или расходнику. Имена сохранены на момент операции."""
    __tablename__ = 'warehouse_movements'
    __table_args__ = (
        db.CheckConstraint('(device_id IS NULL) <> (item_id IS NULL)', name='ck_warehouse_source'),
        db.Index('ix_warehouse_org_history', 'organization_id', 'id'),
        db.Index('ix_warehouse_device_history', 'device_id', 'id'),
        db.Index('ix_warehouse_item_history', 'item_id', 'id'),
    )

    id = Column(Integer, primary_key=True)
    organization_id = Column(Integer, ForeignKey('organizations.id'), nullable=False)
    device_id = Column(Integer, ForeignKey('devices.id'))
    item_id = Column(Integer, ForeignKey('warehouse_items.id'))
    action = Column(String(24), nullable=False)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    actor_id = Column(Integer, ForeignKey('users.id', ondelete='SET NULL'))
    actor_name = Column(String(200), nullable=False)
    employee_id = Column(Integer, ForeignKey('users.id', ondelete='SET NULL'))
    employee_name = Column(String(200))
    old_site = Column(String(200))
    new_site = Column(String(200))
    before = Column(Text)
    after = Column(Text, nullable=False)
    note = Column(Text)
    organization = relationship('Organization')
    device = relationship('Device')
    item = relationship('StockItem')


class PurchaseReceipt(db.Model):
    """Immutable link between procurement and one physical warehouse entry."""
    __tablename__ = 'it_purchase_receipts'
    __table_args__ = (
        db.Index('ix_purchase_receipt_org_purchase', 'organization_id', 'purchase_id', 'id'),
        db.CheckConstraint('quantity IS NULL OR quantity > 0', name='ck_purchase_receipt_quantity'),
        db.CheckConstraint("kind IN ('device', 'new_item', 'item', 'link')", name='ck_purchase_receipt_kind'),
    )
    id = Column(Integer, primary_key=True)
    organization_id = Column(Integer, ForeignKey('organizations.id'), nullable=False)
    purchase_id = Column(Integer, ForeignKey('it_purchases.id'), nullable=False)
    movement_id = Column(Integer, ForeignKey('warehouse_movements.id'), nullable=False, unique=True)
    kind = Column(String(16), nullable=False)
    quantity = Column(Integer)
    unit = Column(String(20))
    request_key = Column(String(36), nullable=False, unique=True)
    fingerprint = Column(String(64), nullable=False)
    actor_id = Column(Integer, nullable=False)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    purchase = relationship('ITPurchase')
    movement = relationship('StockMovement')


class InventoryCheck(db.Model):
    __tablename__ = 'inventory_checks'

    id = Column(Integer, primary_key=True)
    organization_id = Column(Integer, ForeignKey('organizations.id'), nullable=False, index=True)
    site_id = Column(Integer, ForeignKey('inventory_sites.id'), nullable=False)
    site_name = Column(String(200), nullable=False)
    started_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    started_by = Column(String(200), nullable=False)
    closed_at = Column(DateTime)
    closed_by = Column(String(200))
    organization = relationship('Organization')
    site = relationship('Site')
    __table_args__ = (
        db.Index('uq_inventory_open_site', site_id, unique=True,
                 postgresql_where=closed_at.is_(None), sqlite_where=closed_at.is_(None)),
    )


class InventoryLine(db.Model):
    """Снимок реестра. Номер и описание сохраняются даже после удаления устройства."""
    __tablename__ = 'inventory_lines'

    check_id = Column(Integer, ForeignKey('inventory_checks.id', ondelete='CASCADE'), primary_key=True)
    device_number = Column(Integer, primary_key=True)
    name = Column(String(200), nullable=False)
    serial_number = Column(String(100))
    location = Column(String(200))
    status = Column(String(50))
    expected = Column(Boolean, nullable=False)
    expected_site = Column(Text)
    actual_site_id = Column(Integer)
    actual_site = Column(String(200))
    scanned_at = Column(DateTime)
    scanned_by = Column(String(200))
    note = Column(String(500))


class IpSubnet(db.Model):
    __tablename__ = 'ip_subnets'
    __table_args__ = (db.UniqueConstraint('organization_id', 'cidr'),)

    id = Column(Integer, primary_key=True)
    organization_id = Column(Integer, ForeignKey('organizations.id'), nullable=False)
    name = Column(String(120), nullable=False)
    cidr = Column(String(50), nullable=False)
    vlan = Column(Integer)
    gateway = Column(String(45))
    organization = relationship('Organization')


class IpReservation(db.Model):
    __tablename__ = 'ip_reservations'
    __table_args__ = (db.UniqueConstraint('subnet_id', 'address'),)

    id = Column(Integer, primary_key=True)
    subnet_id = Column(Integer, ForeignKey('ip_subnets.id'), nullable=False)
    address = Column(String(45), nullable=False)
    purpose = Column(String(200), nullable=False)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)


class ServiceDeadline(db.Model):
    __tablename__ = 'service_deadlines'
    __table_args__ = (
        db.Index('ix_service_due', 'organization_id', 'archived', 'due_on'),
        db.Index('ix_service_asset_due', 'organization_id', 'device_id', 'kind', 'archived', 'due_on'),
        db.Index('uq_active_asset_deadline', 'organization_id', 'device_id', 'kind', unique=True,
                 postgresql_where=db.text("NOT archived AND device_id IS NOT NULL AND kind IN ('warranty', 'replacement')"),
                 sqlite_where=db.text("NOT archived AND device_id IS NOT NULL AND kind IN ('warranty', 'replacement')")),
    )

    id = Column(Integer, primary_key=True)
    organization_id = Column(Integer, ForeignKey('organizations.id'), nullable=False)
    site_id = Column(Integer, ForeignKey('inventory_sites.id', ondelete='SET NULL'))
    device_id = Column(Integer, ForeignKey('devices.id', ondelete='SET NULL'))
    kind = Column(String(16), nullable=False)
    title = Column(String(200), nullable=False)
    due_on = Column(Date, nullable=False)
    interval_days = Column(Integer, nullable=False, default=0)
    owner = Column(String(120))
    note = Column(Text)
    archived = Column(Boolean, nullable=False, default=False)
    version = Column(Integer, nullable=False, default=1)
    organization = relationship('Organization')
    site = relationship('Site')
    device = relationship('Device')


class DeadlineEvent(db.Model):
    __tablename__ = 'deadline_events'

    id = Column(Integer, primary_key=True)
    deadline_id = Column(Integer, ForeignKey('service_deadlines.id', ondelete='CASCADE'), index=True, nullable=False)
    author_id = Column(Integer, ForeignKey('users.id', ondelete='SET NULL'))
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    action = Column(String(60), nullable=False)
    old_due = Column(Date)
    new_due = Column(Date)
    result = Column(Text)
    author = relationship('User')


class PrinterEvent(db.Model):
    __tablename__ = 'printer_events'
    __table_args__ = (db.Index('ix_printer_events_device', 'device_id', 'id'),)

    id = Column(Integer, primary_key=True)
    device_id = Column(Integer, ForeignKey('devices.id'), nullable=False)
    movement_id = Column(Integer, ForeignKey('warehouse_movements.id'), unique=True)
    action = Column(String(16), nullable=False)
    cartridge = Column(String(200))
    meter = Column(Integer)
    note = Column(Text)
    actor_name = Column(String(200), nullable=False)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    movement = relationship('StockMovement', backref=backref('printer_event', uselist=False))


class NewsPost(db.Model):
    """Internal news; NULL organization is a deliberate company-wide audience."""
    __tablename__ = 'news_posts'
    __table_args__ = (
        db.Index('ix_news_org_feed', 'organization_id', 'pinned', 'published_at', 'id'),
        db.CheckConstraint('NOT pinned OR published_at IS NOT NULL', name='ck_news_pin_published'),
        db.CheckConstraint('version >= 1', name='ck_news_version'),
    )

    id = Column(Integer, primary_key=True)
    # RESTRICT organization deletion: do not accidentally convert its private news to global.
    organization_id = Column(Integer, ForeignKey('organizations.id', ondelete='RESTRICT'))
    title = Column(String(200), nullable=False)
    body = Column(Text, nullable=False)
    author_id = Column(Integer, ForeignKey('users.id', ondelete='SET NULL'))
    author_name = Column(String(200), nullable=False)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    updated_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    published_at = Column(DateTime)
    pinned = Column(Boolean, nullable=False, default=False)
    version = Column(Integer, nullable=False, default=1)
    organization = relationship('Organization')


class AuditEvent(db.Model):
    """Identifiers are snapshots and must survive deletion of the source records."""
    __tablename__ = 'audit_events'
    __table_args__ = (
        db.Index('ix_audit_org_time', 'organization_id', 'created_at', 'id'),
        db.Index('ix_audit_time', 'created_at', 'id'),
        # Most page renders only need to know whether a recent MFA warning exists.
        db.Index('ix_audit_security_notice_time', 'created_at', 'organization_id',
                 postgresql_where=db.text("resource = 'accounts' AND action IN ('mfa_failed','mfa_disabled')"),
                 sqlite_where=db.text("resource = 'accounts' AND action IN ('mfa_failed','mfa_disabled')")),
    )

    id = Column(Integer, primary_key=True)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    organization_id = Column(Integer)
    actor_id = Column(Integer, nullable=False)
    actor = Column(String(100), nullable=False)
    resource = Column(String(64), nullable=False)
    record_id = Column(Integer, nullable=False)
    action = Column(String(32), nullable=False)


# Marketing workspace: editorial planning is deliberately separate from integrations.
class MarketingCampaign(db.Model):
    __tablename__ = 'marketing_campaigns'
    __table_args__ = (
        db.UniqueConstraint('organization_id', 'name', name='uq_marketing_campaign_org_name'),
        db.UniqueConstraint('id', 'organization_id', name='uq_marketing_campaign_id_org'),
        db.CheckConstraint('version >= 1', name='ck_marketing_campaign_version'),
        db.CheckConstraint('starts_on IS NULL OR ends_on IS NULL OR starts_on <= ends_on', name='ck_marketing_campaign_dates'),
    )
    id = Column(Integer, primary_key=True)
    organization_id = Column(Integer, ForeignKey('organizations.id', ondelete='RESTRICT'), nullable=False, index=True)
    name = Column(String(200), nullable=False)
    goal = Column(Text, nullable=False, default='')
    starts_on = Column(Date)
    ends_on = Column(Date)
    archived = Column(Boolean, nullable=False, default=False)
    version = Column(Integer, nullable=False, default=1)
    request_key = Column(String(36), nullable=False, unique=True)
    created_by = Column(Integer, ForeignKey('users.id', ondelete='SET NULL'))
    created_at = Column(DateTime, nullable=False)
    updated_at = Column(DateTime, nullable=False)
    organization = relationship('Organization')


class MarketingContent(db.Model):
    __tablename__ = 'marketing_content'
    __table_args__ = (
        db.ForeignKeyConstraint(['campaign_id', 'organization_id'], ['marketing_campaigns.id', 'marketing_campaigns.organization_id'],
                                ondelete='RESTRICT', name='fk_marketing_content_campaign_org'),
        db.UniqueConstraint('id', 'organization_id', name='uq_marketing_content_id_org'),
        db.CheckConstraint("status IN ('draft','review','revision','approved','planned','published','cancelled')", name='ck_marketing_content_status'),
        db.CheckConstraint('version >= 1', name='ck_marketing_content_version'),
        db.CheckConstraint("status != 'planned' OR planned_at IS NOT NULL", name='ck_marketing_content_plan'),
        db.CheckConstraint("status != 'published' OR published_at IS NOT NULL", name='ck_marketing_content_published'),
        db.Index('ix_marketing_content_queue', 'organization_id', 'status', 'due_on'),
        db.Index('ix_marketing_content_calendar', 'organization_id', 'planned_at'),
    )
    id = Column(Integer, primary_key=True)
    organization_id = Column(Integer, ForeignKey('organizations.id', ondelete='RESTRICT'), nullable=False)
    campaign_id = Column(Integer, index=True)
    title = Column(String(200), nullable=False)
    brief = Column(Text, nullable=False, default='')
    body = Column(Text, nullable=False, default='')
    channel = Column(String(30), nullable=False)
    format = Column(String(30), nullable=False)
    assignee_id = Column(Integer, ForeignKey('users.id', ondelete='SET NULL'), index=True)
    due_on = Column(Date)
    planned_at = Column(DateTime)  # Calendar date and time in Europe/Moscow (wall clock).
    asset_url = Column(String(2048), nullable=False, default='')
    publication_url = Column(String(2048), nullable=False, default='')
    published_at = Column(DateTime)
    status = Column(String(20), nullable=False, default='draft')
    version = Column(Integer, nullable=False, default=1)
    request_key = Column(String(36), nullable=False, unique=True)
    created_by = Column(Integer, ForeignKey('users.id', ondelete='SET NULL'))
    created_at = Column(DateTime, nullable=False)
    updated_at = Column(DateTime, nullable=False)
    organization = relationship('Organization')
    campaign = relationship('MarketingCampaign', viewonly=True)
    assignee = relationship('User', foreign_keys=[assignee_id])


class MarketingContentEvent(db.Model):
    __tablename__ = 'marketing_content_events'
    id = Column(Integer, primary_key=True)
    content_id = Column(Integer, ForeignKey('marketing_content.id', ondelete='RESTRICT'), nullable=False, index=True)
    actor_id = Column(Integer, ForeignKey('users.id', ondelete='SET NULL'))
    actor_name = Column(String(200), nullable=False)
    action = Column(String(50), nullable=False)
    note = Column(Text, nullable=False, default='')
    created_at = Column(DateTime, nullable=False)


class MarketingPublisher(db.Model):
    __tablename__ = 'marketing_publishers'
    __table_args__ = (
        db.UniqueConstraint('id', 'organization_id', name='uq_marketing_publisher_id_org'),
        db.UniqueConstraint('organization_id', 'channel', 'target', name='uq_marketing_publisher_target'),
        db.CheckConstraint("channel IN ('vk','telegram','max','ok','instagram','facebook','threads','twitter','youtube','rutube','dzen','tiktok','pinterest','tenchat','linkedin','bluesky','mastodon','whatsapp','viber','yappy','discord','reddit','tumblr','twitch','snapchat','google_business','yandex_business','2gis','vk_video','site','email','print','offline','other')", name='ck_marketing_publisher_channel'),
        db.CheckConstraint("(mode = 'auto' AND channel IN ('telegram','max','discord','twitter','vk') AND encrypted_token <> '') OR (mode = 'manual' AND encrypted_token = '')", name='ck_marketing_publisher_mode'),
        db.CheckConstraint('version >= 1', name='ck_marketing_publisher_version'),
    )
    id = Column(Integer, primary_key=True)
    organization_id = Column(Integer, ForeignKey('organizations.id', ondelete='RESTRICT'), nullable=False, index=True)
    name = Column(String(200), nullable=False)
    channel = Column(String(30), nullable=False)
    target = Column(String(100), nullable=False)
    encrypted_token = Column(Text, nullable=False)
    mode = Column(String(10), nullable=False, default='auto', server_default='auto')
    public_url = Column(String(2048), nullable=False, default='', server_default='')
    active = Column(Boolean, nullable=False, default=True)
    version = Column(Integer, nullable=False, default=1)
    created_by = Column(Integer, ForeignKey('users.id', ondelete='SET NULL'))
    created_at = Column(DateTime, nullable=False)
    updated_at = Column(DateTime, nullable=False)
    organization = relationship('Organization')


class MarketingPublication(db.Model):
    __tablename__ = 'marketing_publications'
    __table_args__ = (
        db.ForeignKeyConstraint(['content_id', 'organization_id'], ['marketing_content.id', 'marketing_content.organization_id'],
                                ondelete='RESTRICT', name='fk_marketing_publication_content_org'),
        db.ForeignKeyConstraint(['publisher_id', 'organization_id'], ['marketing_publishers.id', 'marketing_publishers.organization_id'],
                                ondelete='RESTRICT', name='fk_marketing_publication_publisher_org'),
        db.CheckConstraint("status IN ('queued','processing','succeeded','failed','unknown','cancelled')", name='ck_marketing_publication_status'),
        db.CheckConstraint('version >= 1', name='ck_marketing_publication_version'),
        db.Index('ix_marketing_publication_due', 'status', 'scheduled_at', 'id'),
        db.Index('uq_marketing_publication_active', 'content_id', unique=True,
                 postgresql_where=db.text("status IN ('queued','processing','unknown','succeeded')"),
                 sqlite_where=db.text("status IN ('queued','processing','unknown','succeeded')")),
    )
    id = Column(Integer, primary_key=True)
    organization_id = Column(Integer, ForeignKey('organizations.id', ondelete='RESTRICT'), nullable=False, index=True)
    content_id = Column(Integer, nullable=False, index=True)
    publisher_id = Column(Integer, nullable=False, index=True)
    content_version = Column(Integer, nullable=False)
    publisher_version = Column(Integer, nullable=False)
    body = Column(Text, nullable=False)
    channel = Column(String(30), nullable=False)
    target = Column(String(100), nullable=False)
    publisher_name = Column(String(200), nullable=False)
    status = Column(String(20), nullable=False, default='queued')
    version = Column(Integer, nullable=False, default=1)
    request_key = Column(String(36), nullable=False, unique=True)
    requested_by = Column(Integer, ForeignKey('users.id', ondelete='SET NULL'))
    requested_name = Column(String(200), nullable=False)
    requested_at = Column(DateTime, nullable=False)
    scheduled_at = Column(DateTime, nullable=False)  # UTC, unlike MarketingContent.planned_at.
    started_at = Column(DateTime)
    finished_at = Column(DateTime)
    provider_id = Column(String(250), nullable=False, default='')
    error_code = Column(String(100), nullable=False, default='')
    resolution = Column(Text, nullable=False, default='')
    organization = relationship('Organization')
    content = relationship('MarketingContent', viewonly=True)
    publisher = relationship('MarketingPublisher', viewonly=True)


class MarketingAsset(db.Model):
    __tablename__ = 'marketing_assets'
    __table_args__ = (
        db.UniqueConstraint('id', 'organization_id', name='uq_marketing_asset_id_org'),
        db.CheckConstraint('latest_number >= 1 AND version >= 1', name='ck_marketing_asset_version'),
    )
    id = Column(Integer, primary_key=True)
    organization_id = Column(Integer, ForeignKey('organizations.id', ondelete='RESTRICT'), nullable=False, index=True)
    title = Column(String(200), nullable=False)
    category = Column(String(30), nullable=False)
    tags = Column(String(300), nullable=False, default='')
    description = Column(Text, nullable=False, default='')
    archived = Column(Boolean, nullable=False, default=False)
    latest_number = Column(Integer, nullable=False, default=1)
    version = Column(Integer, nullable=False, default=1)
    created_by = Column(Integer, ForeignKey('users.id', ondelete='SET NULL'))
    created_at = Column(DateTime, nullable=False)
    updated_at = Column(DateTime, nullable=False)
    organization = relationship('Organization')


class MarketingAssetVersion(db.Model):
    __tablename__ = 'marketing_asset_versions'
    __table_args__ = (
        db.ForeignKeyConstraint(['asset_id', 'organization_id'], ['marketing_assets.id', 'marketing_assets.organization_id'],
                                ondelete='RESTRICT', name='fk_marketing_asset_version_org'),
        db.UniqueConstraint('id', 'asset_id', 'organization_id', name='uq_marketing_asset_version_id_asset_org'),
        db.UniqueConstraint('asset_id', 'number', name='uq_marketing_asset_version_number'),
        db.CheckConstraint('number >= 1 AND size_bytes > 0', name='ck_marketing_asset_file_size'),
    )
    id = Column(Integer, primary_key=True)
    asset_id = Column(Integer, nullable=False, index=True)
    organization_id = Column(Integer, nullable=False, index=True)
    number = Column(Integer, nullable=False)
    storage_key = Column(String(32), nullable=False, unique=True)
    filename = Column(String(200), nullable=False)
    kind = Column(String(20), nullable=False)
    size_bytes = Column(db.BigInteger, nullable=False)
    sha256 = Column(String(64), nullable=False)
    note = Column(Text, nullable=False, default='')
    request_key = Column(String(36), nullable=False, unique=True)
    uploaded_by = Column(Integer, ForeignKey('users.id', ondelete='SET NULL'))
    uploader_name = Column(String(200), nullable=False)
    created_at = Column(DateTime, nullable=False)
    asset = relationship('MarketingAsset', viewonly=True)


class MarketingContentAsset(db.Model):
    __tablename__ = 'marketing_content_assets'
    __table_args__ = (
        db.ForeignKeyConstraint(['content_id', 'organization_id'], ['marketing_content.id', 'marketing_content.organization_id'],
                                ondelete='RESTRICT', name='fk_marketing_link_content_org'),
        db.ForeignKeyConstraint(['version_id', 'asset_id', 'organization_id'],
                                ['marketing_asset_versions.id', 'marketing_asset_versions.asset_id', 'marketing_asset_versions.organization_id'],
                                ondelete='RESTRICT', name='fk_marketing_link_version_org'),
    )
    content_id = Column(Integer, primary_key=True)
    asset_id = Column(Integer, primary_key=True)
    organization_id = Column(Integer, nullable=False)
    version_id = Column(Integer, nullable=False, index=True)
    attached_at = Column(DateTime, nullable=False)
    version_file = relationship('MarketingAssetVersion', viewonly=True)


class MarketingObservation(db.Model):
    __tablename__ = 'marketing_observations'
    __table_args__ = (
        db.ForeignKeyConstraint(['content_id', 'organization_id'], ['marketing_content.id', 'marketing_content.organization_id'],
                                ondelete='RESTRICT', name='fk_marketing_observation_content_org'),
        db.Index('ix_marketing_observation_latest', 'content_id', 'observed_on', 'id'),
        db.Index('ix_marketing_observation_org_date', 'organization_id', 'observed_on'),
        db.CheckConstraint('views >= 0 AND reach >= 0 AND reactions >= 0 AND comments >= 0 AND shares >= 0 AND clicks >= 0 AND leads >= 0 AND spend_kopecks >= 0 AND revenue_kopecks >= 0',
                           name='ck_marketing_observation_nonnegative'),
    )
    id = Column(Integer, primary_key=True)
    content_id = Column(Integer, nullable=False)
    organization_id = Column(Integer, nullable=False)
    observed_on = Column(Date, nullable=False)
    views = Column(db.BigInteger)
    reach = Column(db.BigInteger)
    reactions = Column(db.BigInteger)
    comments = Column(db.BigInteger)
    shares = Column(db.BigInteger)
    clicks = Column(db.BigInteger)
    leads = Column(db.BigInteger)
    spend_kopecks = Column(db.BigInteger)
    revenue_kopecks = Column(db.BigInteger)
    note = Column(Text, nullable=False, default='')
    recorded_by = Column(Integer, ForeignKey('users.id', ondelete='SET NULL'))
    recorder_name = Column(String(200), nullable=False)
    request_key = Column(String(36), nullable=False, unique=True)
    created_at = Column(DateTime, nullable=False)
    content = relationship('MarketingContent', viewonly=True)
