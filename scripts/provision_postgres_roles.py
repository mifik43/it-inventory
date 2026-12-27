#!/usr/bin/env python3
"""Provision dedicated roles in the inventory DB, without broad ownership reassignment.

The CLI is for the one-shot database administration container, not the web app.
Never print connection strings, SQL, passwords, table contents or raw exceptions.
"""

import argparse
import ast
import os
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

import psycopg2
from psycopg2 import sql
from psycopg2.extensions import encrypt_password

ROOT = Path(__file__).resolve().parents[1]
NAME = re.compile(r"[a-z_][a-z0-9_]{0,62}\Z")
TABLE = re.compile(r"\bCREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?(?:public\.)?([a-z_][a-z0-9_]*)\b", re.IGNORECASE)


class ProvisionError(RuntimeError):
    """Fixed safe operator-facing reason."""


@dataclass(frozen=True)
class Settings:
    host: str
    port: int
    database: str
    admin_user: str
    admin_password: str = field(repr=False)
    app_user: str
    app_password: str = field(repr=False)
    backup_user: str
    backup_password: str = field(repr=False)

    def validate(self):
        if any(not NAME.fullmatch(name) or name.startswith("pg_")
               for name in (self.app_user, self.backup_user)):
            raise ProvisionError("Use simple lowercase dedicated role names (not pg_...).")
        if len({self.admin_user, self.app_user, self.backup_user}) != 3:
            raise ProvisionError("Administrator, application and backup roles must be distinct.")
        if (not self.admin_password or len(self.app_password) < 24 or
                self.app_password.lower().startswith(("replace-with", "change-me"))):
            raise ProvisionError("Set the administrator password and a distinct random application password (24+ characters).")
        if self.backup_password and (len(self.backup_password) < 24 or
                                     self.backup_password.lower().startswith(("replace-with", "change-me"))):
            raise ProvisionError("A remote backup password, if configured, must have 24+ characters.")
        if self.app_password == self.admin_password or (self.backup_password and
                self.backup_password in {self.admin_password, self.app_password}):
            raise ProvisionError("Role passwords must not be shared.")

    def connect(self, user, password):
        return psycopg2.connect(host=self.host, port=self.port, dbname=self.database,
                                user=user, password=password, connect_timeout=5,
                                application_name="inventory_role_setup")


def expected_tables(root=ROOT):
    """Allowlist only actual ORM table declarations and reviewed SQL migrations.

    Do not import the Flask app or retired bundled standalones (startup side effects).
    Site link tables are declared by migrations as well as a dynamic model mapping.
    """
    names = set()
    model_paths = [root / "models.py", root / "templates/chat/chat_models.py",
                   root / "templates/chat/pairing.py"]
    for path in model_paths:
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if (isinstance(node, ast.Assign)
                    and any(isinstance(target, ast.Name) and target.id == "__tablename__" for target in node.targets)
                    and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str)):
                names.add(node.value.value)
    for path in (root / "migrations").glob("*.sql"):
        names.update(TABLE.findall(path.read_text(encoding="utf-8")))
    if not {"users", "devices", "organizations", "documents", "chat_message"} <= names:
        raise ProvisionError("Application table allowlist unavailable; use a complete release image.")
    return names


def role_info(cur, name, database, purpose):
    cur.execute("""
        SELECT oid, rolcanlogin, rolsuper, rolcreatedb, rolcreaterole,
               rolreplication, rolbypassrls, rolinherit,
               shobj_description(oid, 'pg_authid')
        FROM pg_roles WHERE rolname=%s
    """, (name,))
    row = cur.fetchone()
    if row is None:
        return None
    oid, login, *rest = row
    flags, comment = rest[:-1], rest[-1]
    expected = f"it-inventory managed {purpose} role:{database}"
    if not login or any(flags) or comment != expected:
        raise ProvisionError("A proposed role already exists but is not a dedicated, unprivileged managed role; choose an unused name.")
    cur.execute("SELECT 1 FROM pg_auth_members WHERE roleid=%s OR member=%s LIMIT 1", (oid, oid))
    if cur.fetchone():
        raise ProvisionError("A dedicated role has unexpected membership; review it before proceeding.")
    cur.execute("""
        SELECT 1 FROM pg_shdepend
        WHERE refclassid='pg_authid'::regclass AND refobjid=%s AND deptype='o'
          AND dbid<>(SELECT oid FROM pg_database WHERE datname=current_database())
        LIMIT 1
    """, (oid,))
    if cur.fetchone():
        raise ProvisionError("A dedicated role owns objects outside this database; choose an isolated role.")
    return oid


def create_role(cur, name, password, database, purpose):
    # Send a SCRAM verifier, not the raw password in ALTER/CREATE ROLE SQL.
    verifier = encrypt_password(password, name, cur.connection, algorithm="scram-sha-256") if password else None
    cur.execute(sql.SQL("CREATE ROLE {} LOGIN NOINHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS PASSWORD {}")
                .format(sql.Identifier(name), sql.Literal(verifier)))
    cur.execute(sql.SQL("COMMENT ON ROLE {} IS {}")
                .format(sql.Identifier(name), sql.Literal(f"it-inventory managed {purpose} role:{database}")))


def inventory_relations(cur, names):
    cur.execute("""
        SELECT c.oid, c.relname, c.relkind, owner.rolname,
               EXISTS (SELECT 1 FROM pg_depend d WHERE d.classid='pg_class'::regclass
                 AND d.objid=c.oid AND d.refclassid='pg_extension'::regclass AND d.deptype='e')
          FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
          JOIN pg_roles owner ON owner.oid=c.relowner
          WHERE n.nspname='public' AND c.relkind IN ('r','p','v','m','f','S')
          ORDER BY c.relname
    """)
    all_rows = cur.fetchall()
    tables = [row for row in all_rows if row[1] in names]
    if any(row[2] != "r" or row[4] for row in tables):
        raise ProvisionError("An expected inventory table is not an ordinary, non-extension table; manual review required.")
    table_oids = [row[0] for row in tables]
    cur.execute("""
        SELECT DISTINCT c.oid
        FROM pg_depend d JOIN pg_class c ON c.oid=d.objid
        JOIN pg_namespace n ON n.oid=c.relnamespace
        WHERE d.classid='pg_class'::regclass AND d.refclassid='pg_class'::regclass
          AND d.deptype IN ('a','i') AND d.refobjid=ANY(%s::oid[])
          AND n.nspname='public' AND c.relkind='S'
    """, (table_oids,))
    sequence_oids = {row[0] for row in cur.fetchall()}
    sequences = [row for row in all_rows if row[0] in sequence_oids]
    if any(row[4] for row in sequences):
        raise ProvisionError("Unexpected extension-owned sequence; manual review required.")
    known = {*table_oids, *sequence_oids}
    unknown = [row for row in all_rows if row[0] not in known]
    return tables, sequences, unknown


def validate_login(settings, user, password):
    conn = None
    try:
        conn = settings.connect(user, password)
        with conn, conn.cursor() as cur:
            cur.execute("SELECT current_user, current_database()")
            if cur.fetchone() != (user, settings.database):
                raise ProvisionError("Dedicated role login did not match the target.")
    except psycopg2.Error as exc:
        raise ProvisionError("Existing managed role authentication failed. Do not silently rotate passwords; check the protected configuration.") from exc
    finally:
        if conn is not None:
            conn.close()


def provision(settings, mode, names=None):
    """`check` rolls nothing forward; `initialize` cannot transfer old tables.

    Only `apply-existing` permits owner transfer, requires stopped app, and
    changes known ordinary tables plus automatically associated sequences.
    No other database, extension, cluster superuser or key is modified.
    """
    settings.validate()
    names = expected_tables() if names is None else names
    conn = settings.connect(settings.admin_user, settings.admin_password)
    try:
        if mode == "check":
            conn.set_session(readonly=True)
        with conn, conn.cursor() as cur:
            cur.execute("SELECT current_database(), current_user, rolsuper FROM pg_roles WHERE rolname=current_user")
            if cur.fetchone() != (settings.database, settings.admin_user, True):
                raise ProvisionError("Expected the dedicated database and its administrative PostgreSQL account.")
            cur.execute("SET LOCAL search_path TO pg_catalog, public")
            cur.execute("SET LOCAL lock_timeout TO '5s'")
            cur.execute("SET LOCAL statement_timeout TO '120s'")
            if mode != "check":
                # Serializes management runs; locks scoped tables separately below.
                cur.execute("SELECT pg_advisory_xact_lock(731028461, 20261227)")
            app_oid = role_info(cur, settings.app_user, settings.database, "application")
            backup_oid = role_info(cur, settings.backup_user, settings.database, "backup")
            tables, sequences, unknown = inventory_relations(cur, names)
            # This database is dedicated to Inventory. Other user-schema relations
            # would be excluded from a safe ownership transfer and could prevent a
            # complete restricted-role pg_dump. Never grant them access blindly.
            cur.execute("""
                SELECT COUNT(*) FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
                WHERE n.nspname NOT IN ('pg_catalog','information_schema','public')
                  AND n.nspname NOT LIKE 'pg_toast%%' AND n.nspname NOT LIKE 'pg_temp_%%'
                  AND c.relkind IN ('r','p','v','m','f','S')
            """)
            other_schema = cur.fetchone()[0]
            transferable = [r for r in tables if r[3] != settings.app_user]
            if any(r[3] not in {settings.admin_user, settings.app_user} for r in tables + sequences):
                raise ProvisionError("Some inventory objects are owned by another role; no changes made.")
            if any(r[3] in {settings.app_user, settings.backup_user} for r in unknown):
                raise ProvisionError("A dedicated role owns unknown public objects; manual review required.")
            summary = {"tables": len(tables), "sequences": len(sequences),
                       "transfer": len(transferable), "unrelated": len(unknown) + other_schema,
                       "application_exists": bool(app_oid), "backup_exists": bool(backup_oid)}
            if mode == "check":
                return summary
            if unknown or other_schema:
                # A full pg_dump using the restricted backup role (and the safe updater's
                # ownership check) cannot cover unrelated private objects. Do not copy,
                # delete, reassign or broaden permissions on them automatically.
                raise ProvisionError("Unrelated relations are present. Review their ownership and backup requirements before cutover; no changes made.")
            if transferable and mode != "apply-existing":
                raise ProvisionError("Existing tables require explicitly rehearsed owner transfer (--apply-existing). No changes made.")
            if transferable:
                cur.execute("SELECT COUNT(*) FROM pg_stat_activity WHERE datname=current_database() AND backend_type='client backend' AND pid<>pg_backend_pid()")
                if cur.fetchone()[0]:
                    raise ProvisionError("Other database sessions are still active; stop the app and wait for maintenance/backup sessions to finish.")
                for row in transferable:
                    cur.execute(sql.SQL("LOCK TABLE {} IN ACCESS EXCLUSIVE MODE NOWAIT")
                                .format(sql.Identifier("public", row[1])))
            # Existing passwords are verified, never replaced implicitly.
            if app_oid:
                validate_login(settings, settings.app_user, settings.app_password)
            else:
                create_role(cur, settings.app_user, settings.app_password, settings.database, "application")
            if backup_oid:
                if settings.backup_password:
                    validate_login(settings, settings.backup_user, settings.backup_password)
            else:
                create_role(cur, settings.backup_user, settings.backup_password, settings.database, "backup")

            app = sql.Identifier(settings.app_user)
            backup = sql.Identifier(settings.backup_user)
            db = sql.Identifier(settings.database)
            cur.execute(sql.SQL("GRANT CONNECT ON DATABASE {} TO {}, {}").format(db, app, backup))
            # PUBLIC CREATE was default before PostgreSQL 15. Do not let the backup role write.
            cur.execute("REVOKE CREATE ON SCHEMA public FROM PUBLIC")
            cur.execute(sql.SQL("GRANT USAGE, CREATE ON SCHEMA public TO {}").format(app))
            cur.execute(sql.SQL("GRANT USAGE ON SCHEMA public TO {}").format(backup))
            cur.execute(sql.SQL("ALTER ROLE {} IN DATABASE {} SET search_path TO public").format(app, db))
            cur.execute(sql.SQL("ALTER ROLE {} IN DATABASE {} SET search_path TO public").format(backup, db))
            cur.execute(sql.SQL("ALTER ROLE {} IN DATABASE {} SET default_transaction_read_only TO on").format(backup, db))

            for row in transferable:
                cur.execute(sql.SQL("ALTER TABLE {} OWNER TO {}")
                            .format(sql.Identifier("public", row[1]), app))
            # ALTER TABLE OWNER also changes owned sequences; verify before granting backup access.
            tables, sequences, unknown = inventory_relations(cur, names)
            if any(row[3] != settings.app_user for row in tables + sequences):
                raise ProvisionError("Inventory table/sequence ownership is inconsistent; transaction rolled back.")
            for row in tables:
                cur.execute(sql.SQL("GRANT SELECT ON TABLE {} TO {}").format(sql.Identifier("public", row[1]), backup))
            for row in sequences:
                cur.execute(sql.SQL("GRANT SELECT ON SEQUENCE {} TO {}").format(sql.Identifier("public", row[1]), backup))
            cur.execute(sql.SQL("ALTER DEFAULT PRIVILEGES FOR ROLE {} IN SCHEMA public GRANT SELECT ON TABLES TO {}")
                        .format(app, backup))
            cur.execute(sql.SQL("ALTER DEFAULT PRIVILEGES FOR ROLE {} IN SCHEMA public GRANT SELECT ON SEQUENCES TO {}")
                        .format(app, backup))

            cur.execute("SELECT has_schema_privilege(%s,'public','CREATE'), has_database_privilege(%s,current_database(),'CREATE'), has_database_privilege(%s,current_database(),'CREATE')",
                        (settings.backup_user, settings.backup_user, settings.app_user))
            if any(cur.fetchone()):
                raise ProvisionError("Unexpected database or backup CREATE rights; transaction rolled back.")
            for row in tables:
                cur.execute("SELECT has_table_privilege(%s,%s,'INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER')",
                            (settings.backup_user, row[0]))
                if cur.fetchone()[0]:
                    raise ProvisionError("Backup role still has write rights on inventory tables; transaction rolled back.")
            for row in sequences:
                cur.execute("SELECT has_sequence_privilege(%s,%s,'USAGE,UPDATE')", (settings.backup_user,row[0]))
                if cur.fetchone()[0]:
                    raise ProvisionError("Backup role can modify inventory sequences; transaction rolled back.")
        # Authentication and effective flags are verified again after commit (new roles are now visible).
        validate_login(settings, settings.app_user, settings.app_password)
        if settings.backup_password:
            validate_login(settings, settings.backup_user, settings.backup_password)
        return summary
    finally:
        conn.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", dest="mode", action="store_const", const="check")
    mode.add_argument("--initialize", dest="mode", action="store_const", const="initialize")
    mode.add_argument("--apply-existing", dest="mode", action="store_const", const="apply-existing")
    args = parser.parse_args()
    try:
        settings = Settings(os.environ.get("POSTGRES_HOST", "postgres"),
                            int(os.environ.get("POSTGRES_PORT", "5432")),
                            os.environ.get("POSTGRES_DB", "it_inventory"),
                            os.environ.get("POSTGRES_USER", "postgres"),
                            os.environ.get("POSTGRES_PASSWORD", ""),
                            os.environ.get("APP_POSTGRES_USER", "inventory_app"),
                            os.environ.get("APP_POSTGRES_PASSWORD", ""),
                            os.environ.get("BACKUP_POSTGRES_USER", "inventory_backup"),
                            os.environ.get("BACKUP_POSTGRES_PASSWORD", ""))
        if settings.database != "it_inventory":
            raise ProvisionError("Only the dedicated it_inventory database is supported by this CLI.")
        result = provision(settings, args.mode)
        print(f"Role setup {args.mode}: {result['tables']} known tables; {result['sequences']} owned sequences; "
              f"{result['transfer']} tables requiring transfer; {result['unrelated']} unrelated objects untouched.")
        if args.mode == "check":
            print("Read-only check. No database or role changes.")
        else:
            print("Application role verified; backup role is separately restricted to SELECT on application tables/sequences.")
        return 0
    except ProvisionError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except (ValueError, OSError, psycopg2.Error):
        print("PostgreSQL role setup failed. Check the target connection, permissions, lock/maintenance status and protected operator diagnostics.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
