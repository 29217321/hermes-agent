"""Encryption at rest for per-agent secrets (model API tokens): AES-256-GCM, key from MODEL_CONFIG_KEY."""

from __future__ import annotations

import hmac
import os
from uuid import UUID

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

_NONCE_BYTES = 12


class SecretBox:
    """Stored form is ``nonce || ciphertext+tag``. ``context`` (the agent id) is authenticated
    associated data, so a ciphertext copied onto another agent's row fails to decrypt."""

    def __init__(self, key: bytes) -> None:
        if len(key) != 32:
            raise ValueError("SecretBox needs a 32-byte key")
        self._aead = AESGCM(key)
        self._relay_key = hmac.digest(key, b"tanggou:relay:v1", "sha256")

    def relay_token(self, agent_id: UUID) -> str:
        signature = hmac.digest(self._relay_key, agent_id.bytes, "sha256")
        return f"tg-{agent_id.hex}.{signature.hex()}"

    def encrypt(self, plaintext: str, context: str) -> bytes:
        nonce = os.urandom(_NONCE_BYTES)
        return nonce + self._aead.encrypt(nonce, plaintext.encode(), context.encode())

    def decrypt(self, blob: bytes, context: str) -> str:
        """Raises ``ValueError`` when the data or key does not match."""
        try:
            return self._aead.decrypt(blob[:_NONCE_BYTES], blob[_NONCE_BYTES:], context.encode()).decode()
        except InvalidTag:
            raise ValueError("secret cannot be decrypted with this key and context") from None
