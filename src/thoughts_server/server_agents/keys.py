# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2026 Tommaso Bendinelli
"""The person's Anthropic API key at rest: sealed with the server's secret, never stored or shown plain.

The secret is 32 random bytes in a file only the server's account reads (0600 in a 0700 folder), made on
first use: by default ``<state_root>/server-agents/secret.key`` of each Library, or the one file
``THOUGHTS_SERVER_AGENTS_SECRET_FILE`` names. A key is sealed with AES-256-GCM (``cryptography``), a fresh
96-bit nonce per seal, and the Library's ID as associated data, so a sealed key copied into another
Library's database does not open there. The database alone (a dump, a backup) therefore holds no usable
key; the secret file alone holds no key at all.

Format: ``b"\\x01" + nonce (12 bytes) + ciphertext and tag``.
"""

from __future__ import annotations

import os
import secrets
import threading
from pathlib import Path

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

VERSION = b"\x01"
SECRET_BYTES = 32
NONCE_BYTES = 12


class KeyUnreadable(Exception):
    """A sealed key that this server's secret cannot open (the secret file was replaced or lost)."""


class KeyBox:
    def __init__(self, secret_file: Path, library_id: str):
        self.secret_file = Path(secret_file)
        self.associated = f"thoughts-server-agent-key:v1:{library_id}".encode()
        self._secret: bytes | None = None
        self._lock = threading.Lock()

    def _load(self) -> bytes:
        with self._lock:
            if self._secret is not None:
                return self._secret
            path = self.secret_file
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            try:
                descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            except FileExistsError:
                secret = path.read_bytes()
            else:
                secret = secrets.token_bytes(SECRET_BYTES)
                try:
                    os.write(descriptor, secret)
                    os.fsync(descriptor)
                finally:
                    os.close(descriptor)
            if len(secret) != SECRET_BYTES:
                raise KeyUnreadable(
                    f"the server agents' secret file {path} does not hold {SECRET_BYTES} bytes"
                )
            self._secret = secret
            return secret

    def seal(self, api_key: str) -> bytes:
        nonce = secrets.token_bytes(NONCE_BYTES)
        return VERSION + nonce + AESGCM(self._load()).encrypt(nonce, api_key.encode("utf-8"), self.associated)

    def open(self, sealed: bytes) -> str:
        if not sealed or sealed[:1] != VERSION or len(sealed) <= 1 + NONCE_BYTES:
            raise KeyUnreadable("the stored key is not in a known format")
        nonce, body = sealed[1 : 1 + NONCE_BYTES], sealed[1 + NONCE_BYTES :]
        try:
            return AESGCM(self._load()).decrypt(nonce, body, self.associated).decode("utf-8")
        except Exception as error:  # InvalidTag, UnicodeDecodeError: never say more about a key
            raise KeyUnreadable("the stored key cannot be opened with this server's secret") from error


def last4(api_key: str) -> str:
    return api_key[-4:] if len(api_key) >= 8 else ""
