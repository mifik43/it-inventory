# check_schema.py
from app import app
from templates.base.database_helper import db
from sqlalchemy import inspect
from models import (PasswordEntry, PasswordAttachment, PasswordFolder,
                    PasswordHistory, PasswordAccess)

with app.app_context():
    inspector = inspect(db.engine)
    
    tables = [PasswordFolder, PasswordEntry, PasswordAttachment,
              PasswordHistory, PasswordAccess]
    
    for model in tables:
        table = model.__tablename__
        try:
            db_cols = {c['name'] for c in inspector.get_columns(table)}
        except Exception as e:
            print(f'\n❌ {table}: таблица не найдена ({e})')
            continue
        
        model_cols = {c.name for c in model.__table__.columns}
        
        missing_in_db = model_cols - db_cols
        missing_in_model = db_cols - model_cols
        
        print(f'\n=== {table} ===')
        if missing_in_db:
            print(f'  ❌ В модели есть, в БД нет: {sorted(missing_in_db)}')
        if missing_in_model:
            print(f'  ⚠️  В БД есть, в модели нет: {sorted(missing_in_model)}')
        if not missing_in_db and not missing_in_model:
            print('  ✓ Всё совпадает')