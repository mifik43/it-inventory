import base64
import os
import secrets
import string

from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import hashes, padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

PREFIX = 'v2:'


def vault_cipher():
    key = os.environ.get('PASSWORD_VAULT_KEY')
    if not key:
        raise ValueError('Не задан PASSWORD_VAULT_KEY.')
    try:
        return Fernet(key.encode('ascii'))
    except (ValueError, UnicodeError) as exc:
        raise ValueError(
            'Некорректный PASSWORD_VAULT_KEY: задайте Fernet-ключ '
            'из 32 байт в URL-safe Base64.'
        ) from exc


def encrypt_password(plain):
    return PREFIX + vault_cipher().encrypt(plain.encode('utf-8')).decode('ascii')


def decrypt_password(encrypted):
    if not encrypted.startswith(PREFIX):
        raise ValueError('Требуется миграция старого хранилища.')
    try:
        return vault_cipher().decrypt(encrypted[len(PREFIX):].encode('ascii')).decode('utf-8')
    except (InvalidToken, UnicodeError) as exc:
        raise ValueError('Запись не прошла проверку целостности или ключ неверен.') from exc


def decrypt_legacy(encrypted):
    # Only the offline migration reads CBC. Never guess a key or padding.
    password = os.environ.get('PASSWORD_MANAGER_KEY')
    if not password:
        raise ValueError('Для миграции нужен прежний PASSWORD_MANAGER_KEY.')
    if not encrypted:
        return ''
    salt = os.environ.get('PASSWORD_MANAGER_SALT') or 'salt_1234567890'
    key = PBKDF2HMAC(algorithm=hashes.SHA256(), length=32, salt=salt.encode(),
                     iterations=100000).derive(password.encode())
    raw = base64.b64decode(encrypted, validate=True)
    decryptor = Cipher(algorithms.AES(key), modes.CBC(raw[:16])).decryptor()
    padded = decryptor.update(raw[16:]) + decryptor.finalize()
    unpad = padding.PKCS7(128).unpadder()
    return (unpad.update(padded) + unpad.finalize()).decode('utf-8')


def generate_password(length: int = 16, use_uppercase: bool = True,
                      use_digits: bool = True, use_symbols: bool = True) -> str:
    groups = [string.ascii_lowercase]
    if use_uppercase:
        groups.append(string.ascii_uppercase)
    if use_digits:
        groups.append(string.digits)
    if use_symbols:
        groups.append('!@#$%^&*()_+-=')
    if length < len(groups):
        raise ValueError('Недостаточная длина для выбранных групп символов')
    alphabet = ''.join(groups)
    result = [secrets.choice(group) for group in groups]
    result.extend(secrets.choice(alphabet) for _ in range(length - len(groups)))
    secrets.SystemRandom().shuffle(result)
    return ''.join(result)
