from pathlib import Path

from sqlalchemy import inspect, text

from templates.base.database_helper import db


def apply_sql_migrations(app):
    """Apply additive SQL migrations in filename order before feature initialization."""
    migrations_dir = Path(app.root_path) / "migrations"
    if not migrations_dir.is_dir():
        return

    files = sorted(migrations_dir.glob("*.sql"), key=lambda path: path.name)
    if not files:
        return

    with app.app_context():
        # The first chat migration already references users. Bootstrap only a
        # fresh schema, preserving migration order for existing installations.
        if not inspect(db.engine).get_table_names():
            db.create_all()
        for migration in files:
            sql = migration.read_text(encoding="utf-8").strip()
            if not sql:
                continue
            try:
                db.session.execute(text(sql))
                db.session.commit()
            except Exception as exc:
                db.session.rollback()
                app.logger.exception("Migration failed: %s", migration.name)
                raise RuntimeError(
                    f"Не удалось применить миграцию {migration.name}: {exc}. "
                    "Администратор PostgreSQL должен выдать приложение права USAGE "
                    "и CREATE в схеме public и передать приложению владение существующими "
                    "таблицами (ALTER TABLE public.<table> OWNER TO <роль_приложения>)."
                ) from exc
