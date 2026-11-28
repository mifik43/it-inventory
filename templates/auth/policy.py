"""Правила для новых паролей; существующие пароли проверяются без изменений."""
from werkzeug.security import generate_password_hash


def hash_password(value):
    return generate_password_hash(value, method='scrypt:32768:8:3')


PASSWORD_HINT = 'Используйте от 15 до 128 символов. Можно использовать пробелы.'


def valid_password(value):
    return isinstance(value, str) and 15 <= len(value) <= 128 and bool(value.strip())
