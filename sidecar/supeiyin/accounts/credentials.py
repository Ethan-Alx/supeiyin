from __future__ import annotations

import threading
from typing import Protocol
from uuid import uuid4

import keyring


class KeyringBackend(Protocol):
    def set_password(self, service: str, username: str, password: str) -> None: ...

    def get_password(self, service: str, username: str) -> str | None: ...

    def delete_password(self, service: str, username: str) -> None: ...


class CredentialStore:
    def __init__(
        self,
        service: str = "SuPeiYin.AzureSpeech",
        backend: KeyringBackend | None = None,
    ) -> None:
        self.service = service
        self.backend = backend or keyring
        self._cache: dict[str, str] = {}
        self._cache_lock = threading.RLock()
        self._read_locks: dict[str, threading.Lock] = {}

    def put(self, secret: str, *, credential_id: str | None = None) -> str:
        if not secret.strip():
            raise ValueError("credential secret cannot be empty")
        next_credential_id = credential_id or str(uuid4())
        self.backend.set_password(self.service, next_credential_id, secret)
        with self._cache_lock:
            self._cache[next_credential_id] = secret
        return next_credential_id

    def get(self, credential_id: str) -> str | None:
        with self._cache_lock:
            cached = self._cache.get(credential_id)
            read_lock = self._read_locks.setdefault(
                credential_id,
                threading.Lock(),
            )
        if cached is not None:
            return cached
        with read_lock:
            with self._cache_lock:
                cached = self._cache.get(credential_id)
            if cached is not None:
                return cached
            secret = self.backend.get_password(self.service, credential_id)
            if secret is not None:
                with self._cache_lock:
                    self._cache[credential_id] = secret
            return secret

    def delete(self, credential_id: str) -> None:
        self.backend.delete_password(self.service, credential_id)
        with self._cache_lock:
            self._cache.pop(credential_id, None)
