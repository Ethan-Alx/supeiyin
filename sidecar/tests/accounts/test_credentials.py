import time
from concurrent.futures import ThreadPoolExecutor

from supeiyin.accounts.credentials import CredentialStore


class MemoryKeyring:
    def __init__(self) -> None:
        self.values: dict[tuple[str, str], str] = {}

    def set_password(self, service: str, username: str, password: str) -> None:
        self.values[(service, username)] = password

    def get_password(self, service: str, username: str) -> str | None:
        return self.values.get((service, username))

    def delete_password(self, service: str, username: str) -> None:
        self.values.pop((service, username), None)


def test_secret_is_stored_only_in_keyring() -> None:
    backend = MemoryKeyring()
    store = CredentialStore(service="SuPeiYin-Test", backend=backend)

    credential_id = store.put("secret-value")

    assert credential_id != "secret-value"
    assert store.get(credential_id) == "secret-value"
    assert backend.values == {("SuPeiYin-Test", credential_id): "secret-value"}


def test_delete_removes_secret() -> None:
    backend = MemoryKeyring()
    store = CredentialStore(service="SuPeiYin-Test", backend=backend)
    credential_id = store.put("secret-value")

    store.delete(credential_id)

    assert store.get(credential_id) is None


def test_repeated_get_uses_process_cache_after_keyring_read() -> None:
    class CountingKeyring(MemoryKeyring):
        def __init__(self) -> None:
            super().__init__()
            self.get_calls = 0

        def get_password(self, service: str, username: str) -> str | None:
            self.get_calls += 1
            return super().get_password(service, username)

    backend = CountingKeyring()
    backend.values[("SuPeiYin-Test", "saved-credential")] = "secret-value"
    store = CredentialStore(service="SuPeiYin-Test", backend=backend)

    assert store.get("saved-credential") == "secret-value"
    assert store.get("saved-credential") == "secret-value"
    assert backend.get_calls == 1


def test_concurrent_gets_share_one_keyring_read() -> None:
    class SlowCountingKeyring(MemoryKeyring):
        def __init__(self) -> None:
            super().__init__()
            self.get_calls = 0

        def get_password(self, service: str, username: str) -> str | None:
            self.get_calls += 1
            time.sleep(0.1)
            return super().get_password(service, username)

    backend = SlowCountingKeyring()
    backend.values[("SuPeiYin-Test", "saved-credential")] = "secret-value"
    store = CredentialStore(service="SuPeiYin-Test", backend=backend)

    with ThreadPoolExecutor(max_workers=2) as executor:
        values = list(executor.map(store.get, ["saved-credential"] * 2))

    assert values == ["secret-value", "secret-value"]
    assert backend.get_calls == 1
