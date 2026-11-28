import os
from pathlib import Path
from dotenv import load_dotenv
from sqlalchemy.engine import URL

load_dotenv(Path(__file__).resolve().with_name('.env'))
load_dotenv(Path.home() / '.config/it-inventory/local.env', override=False)

def get_connection_string():
    # URL.create handles delimiters in generated passwords and Unix socket paths.
    return URL.create('postgresql', username=os.getenv('POSTGRES_USER', 'postgres'),
                      password=os.getenv('POSTGRES_PASSWORD'), host=os.getenv('POSTGRES_HOST', 'localhost'),
                      port=int(os.getenv('POSTGRES_PORT', '5432')), database=os.getenv('POSTGRES_DB', 'it_inventory'))


class Config:
    SECRET_KEY = os.environ.get('SECRET_KEY')
    PUBLIC_ORIGIN = os.environ.get('PUBLIC_ORIGIN')
    
    SESSION_COOKIE_SAMESITE = 'Lax'
    SESSION_COOKIE_SECURE = os.getenv('SESSION_COOKIE_SECURE', 'true').lower() != 'false'
    SESSION_COOKIE_HTTPONLY = True
    MAX_CONTENT_LENGTH = 64 * 1024 * 1024

    # PostgreSQL конфигурация
    POSTGRES_HOST = os.environ.get('POSTGRES_HOST', 'localhost')
    POSTGRES_PORT = os.environ.get('POSTGRES_PORT', '5432')
    POSTGRES_DB = os.environ.get('POSTGRES_DB', 'it_inventory')
    POSTGRES_USER = os.environ.get('POSTGRES_USER', 'postgres')
    POSTGRES_PASSWORD = os.environ.get('POSTGRES_PASSWORD')
    SQLALCHEMY_ENGINE_OPTIONS = {
        'pool_size': 10,
        'pool_recycle': 3600,
        'pool_pre_ping': True,
        'max_overflow': 20,
        'pool_timeout': 60,  # увеличил таймаут
    }
    SQLALCHEMY_DATABASE_URI = get_connection_string()
    SQLALCHEMY_TRACK_MODIFICATIONS = False
    
    # Настройки логирования
    LOG_LEVEL = os.environ.get('LOG_LEVEL', 'INFO')
    LOG_DIR = os.environ.get('LOG_DIR', 'logs')

config = Config()