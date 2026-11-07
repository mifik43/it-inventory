import os
import base64
import secrets
import string
from cryptography.hazmat.primitives import hashes, padding as sym_padding
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.backends import default_backend

MASTER_PASSWORD = os.environ.get('PASSWORD_MANAGER_KEY', 'REDACTED_FROM_HISTORY')
SALT = os.environ.get('PASSWORD_MANAGER_SALT', 'REDACTED_FROM_HISTORY').encode()


def _derive_key(password: str = MASTER_PASSWORD, salt: bytes = SALT) -> bytes:
    kdf = PBKDF2HMAC(
        algorithm=hashes.SHA256(),
        length=32,
        salt=salt,
        iterations=100000,
        backend=default_backend()
    )
    return kdf.derive(password.encode())


def encrypt_password(plain: str) -> str:
    """Шифрует пароль AES-256-CBC с PKCS7 padding."""
    if not plain:
        return ''
    key = _derive_key()
    iv = os.urandom(16)

    # ВАЖНО: длина считается в БАЙТАХ, а не в символах
    data = plain.encode('utf-8')
    padder = sym_padding.PKCS7(128).padder()
    padded = padder.update(data) + padder.finalize()

    cipher = Cipher(algorithms.AES(key), modes.CBC(iv), backend=default_backend())
    encryptor = cipher.encryptor()
    encrypted = encryptor.update(padded) + encryptor.finalize()
    return base64.b64encode(iv + encrypted).decode()


def decrypt_password(encrypted: str) -> str:
    """Расшифровывает пароль. Возвращает пустую строку при ошибке."""
    if not encrypted:
        return ''
    try:
        key = _derive_key()
        raw = base64.b64decode(encrypted)
        iv = raw[:16]
        ct = raw[16:]

        # Если длина не кратна 16 — данные повреждены
        if len(ct) % 16 != 0:
            return ''

        cipher = Cipher(algorithms.AES(key), modes.CBC(iv), backend=default_backend())
        decryptor = cipher.decryptor()
        padded = decryptor.update(ct) + decryptor.finalize()

        try:
            unpadder = sym_padding.PKCS7(128).unpadder()
            data = unpadder.update(padded) + unpadder.finalize()
        except Exception:
            # fallback для старых записей с нулевым padding
            data = padded.rstrip(b'\x00')

        return data.decode('utf-8', errors='replace')
    except Exception:
        return ''


def generate_password(length: int = 16, use_uppercase: bool = True,
                      use_digits: bool = True, use_symbols: bool = True) -> str:
    chars = string.ascii_lowercase
    if use_uppercase:
        chars += string.ascii_uppercase
    if use_digits:
        chars += string.digits
    if use_symbols:
        chars += '!@#$%^&*()_+-='
    return ''.join(secrets.choice(chars) for _ in range(length))