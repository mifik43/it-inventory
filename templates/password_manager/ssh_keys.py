"""Validation of user-supplied SSH private keys for encrypted vault storage."""
import base64

from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives.serialization import load_ssh_private_key

MAX_SSH_KEY = 16384


def normalize_ssh_key(value):
    """Accept only a bounded OpenSSH private key, including encrypted keys.

    No passphrase is read or guessed. Guacamole may ask for it interactively.
    """
    if not isinstance(value, str) or len(value) > MAX_SSH_KEY:
        raise ValueError('Нужен приватный ключ OpenSSH размером до 16 КБ.')
    key = value.strip().replace('\r\n', '\n')
    begin, end = '-----BEGIN OPENSSH PRIVATE KEY-----', '-----END OPENSSH PRIVATE KEY-----'
    lines = key.splitlines()
    if len(lines) < 3 or lines[0] != begin or lines[-1] != end:
        raise ValueError('В хранилище должен быть приватный ключ OpenSSH, а не пароль или публичный ключ.')
    try:
        raw = base64.b64decode(''.join(lines[1:-1]), validate=True)
    except (ValueError, UnicodeError):
        raise ValueError('Некорректный формат приватного ключа OpenSSH.') from None
    if not raw.startswith(b'openssh-key-v1\x00') or len(raw) < 40:
        raise ValueError('Некорректный формат приватного ключа OpenSSH.')
    normalized = key + '\n'
    try:
        # Validate unencrypted keys cryptographically; an encrypted key may
        # only be checked further by its owner using the passphrase.
        load_ssh_private_key(normalized.encode('ascii'), password=None)
    except TypeError:
        pass  # The private key is password protected.
    except (ValueError, UnicodeError, UnsupportedAlgorithm):
        raise ValueError('Некорректный или неподдерживаемый приватный ключ OpenSSH.') from None
    return normalized
