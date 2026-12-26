import base64
import hashlib
from nacl.public import PrivateKey, PublicKey, Box
from nacl.secret import SecretBox
from nacl.utils import random as nacl_random
from nacl.encoding import Base64Encoder


# ---------- Идентичность и MITM ----------

def generate_identity_keypair() -> tuple[str, str, str]:
    """Возвращает (private_key_b64, public_key_b64, fingerprint)."""
    priv = PrivateKey.generate()
    pub = priv.public_key
    priv_b64 = priv.encode(Base64Encoder).decode()
    pub_b64 = pub.encode(Base64Encoder).decode()
    fingerprint = hashlib.sha256(pub_b64.encode()).hexdigest()
    return priv_b64, pub_b64, fingerprint


def compute_fingerprint(public_key_b64: str) -> str:
    return hashlib.sha256(public_key_b64.encode()).hexdigest()


# ---------- Шифрование 1:1 (статичный X25519 + XSalsa20-Poly1305) ----------
#
# ВАЖНО: это НЕ Double Ratchet. Общий секрет пары статичен, forward
# secrecy не обеспечивается. Криптостойкость — на уровне NaCl Box.
# Для настоящего ratchet нужен DoubleRatchetSession из chat_models.py.

def encrypt_1to1(own_private_b64, peer_public_b64, plaintext):
    own_priv = PrivateKey(own_private_b64.encode(), encoder=Base64Encoder)
    peer_pub = PublicKey(peer_public_b64.encode(), encoder=Base64Encoder)
    box = Box(own_priv, peer_pub)
    encrypted = box.encrypt(plaintext.encode("utf-8"))
    return base64.b64encode(encrypted).decode()


def decrypt_1to1(own_private_b64, peer_public_b64, ciphertext_b64):
    own_priv = PrivateKey(own_private_b64.encode(), encoder=Base64Encoder)
    peer_pub = PublicKey(peer_public_b64.encode(), encoder=Base64Encoder)
    box = Box(own_priv, peer_pub)
    decrypted = box.decrypt(base64.b64decode(ciphertext_b64))
    return decrypted.decode("utf-8")


# ---------- Sender Keys для групп ----------

class SenderKeyRatchet:
    """Простая цепочка Sender Key (HMAC-SHA256) для группового чата."""

    def __init__(self, chain_key_b64: str, counter: int = 0):
        self.chain_key = base64.b64decode(chain_key_b64)
        self.counter = counter

    @classmethod
    def create(cls) -> "SenderKeyRatchet":
        chain_key = nacl_random(32)
        return cls(base64.b64encode(chain_key).decode(), counter=0)

    def advance(self) -> bytes:
        """Возвращает ключ для текущего сообщения и сдвигает цепочку."""
        message_key = hashlib.sha256(
            self.chain_key + b"msg" + str(self.counter).encode()
        ).digest()
        self.chain_key = hashlib.sha256(self.chain_key + b"chain").digest()
        self.counter += 1
        return message_key

    def to_dict(self) -> dict:
        return {
            "chain_key": base64.b64encode(self.chain_key).decode(),
            "counter": self.counter,
        }


def encrypt_group_message(sender_key: SenderKeyRatchet, plaintext: str) -> tuple[str, int]:
    """Шифрует сообщение и возвращает (ciphertext_b64, counter)."""
    msg_key = sender_key.advance()
    box = SecretBox(msg_key)
    encrypted = box.encrypt(plaintext.encode("utf-8"))
    return base64.b64encode(encrypted).decode(), sender_key.counter - 1


def decrypt_group_message(
    sender_key_chain: bytes, counter: int, ciphertext_b64: str
) -> str:
    """Дешифрует сообщение, зная chain key и counter.

    Выбрасывает ValueError при некорректном counter (раньше при
    counter < 0 падало с UnboundLocalError на msg_key).
    """
    if counter < 0:
        raise ValueError(f"Отрицательный counter: {counter}")

    # Восстанавливаем цепочку до нужного counter
    chain = sender_key_chain
    msg_key = None
    for i in range(counter + 1):
        msg_key = hashlib.sha256(chain + b"msg" + str(i).encode()).digest()
        chain = hashlib.sha256(chain + b"chain").digest()

    box = SecretBox(msg_key)
    decrypted = box.decrypt(base64.b64decode(ciphertext_b64))
    return decrypted.decode("utf-8")
