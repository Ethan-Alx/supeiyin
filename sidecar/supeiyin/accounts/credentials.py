from __future__ import annotations

import threading
from typing import Protocol
from uuid import uuid4

import keyring
from keyring.errors import PasswordDeleteError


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
        self._key_locks: dict[str, threading.Lock] = {}

    def _lock_for(self, credential_id: str) -> threading.Lock:
        with self._cache_lock:
            return self._key_locks.setdefault(credential_id, threading.Lock())

    def put(self, secret: str, *, credential_id: str | None = None) -> str:
        cleaned = secret.strip()
        if not cleaned:
            raise ValueError("credential secret cannot be empty")
        next_credential_id = credential_id or str(uuid4())
        with self._lock_for(next_credential_id):
            self.backend.set_password(self.service, next_credential_id, cleaned)
            with self._cache_lock:
                self._cache[next_credential_id] = cleaned
        return next_credential_id

    def get(self, credential_id: str) -> str | None:
        with self._cache_lock:
            cached = self._cache.get(credential_id)
        if cached is not None:
            return cached
        with self._lock_for(credential_id):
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
        with self._lock_for(credential_id):
            try:
                self.backend.delete_password(self.service, credential_id)
            except PasswordDeleteError:
                pass
            finally:
                with self._cache_lock:
                    self._cache.pop(credential_id, None)
