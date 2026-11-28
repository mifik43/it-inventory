# add_org_columns.py
import psycopg2
from config import config

def add_columns():
    conn = psycopg2.connect(
        host=config.POSTGRES_HOST,
        port=config.POSTGRES_PORT,
        dbname=config.POSTGRES_DB,
        user=config.POSTGRES_USER,
        password=config.POSTGRES_PASSWORD
    )
    conn.autocommit = True
    cur = conn.cursor()

    columns = [
        ('full_name', 'VARCHAR(500)'),
        ('ogrn', 'VARCHAR(20)'),
        ('kpp', 'VARCHAR(20)'),
        ('okpo', 'VARCHAR(20)'),
        ('okved', 'VARCHAR(100)'),
        ('website', 'VARCHAR(200)'),
        ('actual_address', 'VARCHAR(300)'),
        ('bank_name', 'VARCHAR(300)'),
        ('bank_bik', 'VARCHAR(20)'),
        ('bank_account', 'VARCHAR(30)'),
        ('bank_corr_account', 'VARCHAR(30)'),
    ]

    for col, col_type in columns:
        try:
            cur.execute(f'ALTER TABLE organizations ADD COLUMN IF NOT EXISTS {col} {col_type}')
            print(f'✓ Добавлен столбец {col}')
        except Exception as e:
            print(f'✗ Ошибка при добавлении {col}: {e}')

    cur.close()
    conn.close()
    print('\n✅ Готово!')

if __name__ == '__main__':
    add_columns()