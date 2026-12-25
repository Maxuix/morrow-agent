"""Step 6 regressions: default file backend and explicit fake keyring selection."""

from __future__ import annotations

import os
import stat
import sys
import types

from morrow.bootstrap import CREDENTIAL_STORE_ENV, build_application
from morrow.core.credentials import DEFAULT_CREDENTIAL_BACKEND


def test_uninjected_default_uses_file_credential_store_without_importing_keyring(
    tmp_path, monkeypatch
):
    monkeypatch.delenv(CREDENTIAL_STORE_ENV, raising=False)
    monkeypatch.delenv("MORROW_DEMO_API_KEY", raising=False)
    monkeypatch.delitem(sys.modules, "keyring", raising=False)

    state_root = tmp_path / "fresh-state"
    app = build_application(state_root=state_root)
    assert DEFAULT_CREDENTIAL_BACKEND == "file"
    assert app.credential_backend == "file"
    assert app.credential_env_override is False
    assert app.credentials.source == "file"
    assert "keyring" not in sys.modules

    app.provider_service.add_provider(
        "demo",
        adapter_id="openai-compatible",
        base_url="https://api.example.test/v1",
        secret="default-file-secret",
    )
    cred_path = state_root / "credentials.json"
    assert cred_path.is_file()
    if os.name == "posix":
        assert stat.S_IMODE(cred_path.stat().st_mode) == 0o600
    assert "keyring" not in sys.modules

    reloaded = build_application(state_root=state_root)
    assert reloaded.credential_backend == "file"
    ref = reloaded.provider_service.provider("demo").credential_ref
    assert ref is not None
    assert reloaded.credentials.get(ref.ref) == "default-file-secret"
    assert "keyring" not in sys.modules


def test_explicit_keyring_backend_uses_fake_keyring_module(tmp_path, monkeypatch):
    stored: dict[tuple[str, str], str] = {}
    fake_keyring = types.ModuleType("keyring")
    fake_errors = types.ModuleType("keyring.errors")

    class KeyringError(Exception):
        pass

    fake_errors.KeyringError = KeyringError
    fake_keyring.errors = fake_errors

    def get_password(service: str, name: str) -> str | None:
        return stored.get((service, name))

    def set_password(service: str, name: str, value: str) -> None:
        stored[(service, name)] = value

    def delete_password(service: str, name: str) -> None:
        stored.pop((service, name), None)

    fake_keyring.get_password = get_password
    fake_keyring.set_password = set_password
    fake_keyring.delete_password = delete_password
    monkeypatch.setitem(sys.modules, "keyring", fake_keyring)
    monkeypatch.setitem(sys.modules, "keyring.errors", fake_errors)
    monkeypatch.delenv(CREDENTIAL_STORE_ENV, raising=False)
    monkeypatch.delenv("MORROW_DEMO_API_KEY", raising=False)

    # 1. Explicit GlobalConfig.credential_store: keyring
    state_root = tmp_path / "keyring-state"
    state_root.mkdir(mode=0o700)
    (state_root / "config.yaml").write_text(
        "schema_version: 2\nrevision: 1\ncredential_store: keyring\n",
        encoding="utf-8",
    )
    app = build_application(state_root=state_root)
    assert app.credential_backend == "keyring"
    assert app.credential_env_override is False
    assert app.credentials.source == "keyring"
    app.credentials.set("provider:demo:1", "fake-keyring-secret")
    assert not (state_root / "credentials.json").exists()
    assert app.credentials.get("provider:demo:1") == "fake-keyring-secret"

    # 2. Explicit MORROW_CREDENTIAL_STORE=keyring overrides default file backend
    other_root = tmp_path / "env-override-state"
    monkeypatch.setenv(CREDENTIAL_STORE_ENV, "keyring")
    overridden = build_application(state_root=other_root)
    assert overridden.credential_backend == "keyring"
    assert overridden.credential_env_override is True
    assert overridden.credentials.get("provider:demo:1") == "fake-keyring-secret"
    assert not (other_root / "credentials.json").exists()


def test_keyring_import_failure_is_sanitized(monkeypatch):
    import sys

    import pytest

    from morrow.adapters.credentials.keyring import KeyringCredentialStore
    from morrow.core.credentials import CredentialAccessError

    monkeypatch.setitem(sys.modules, "keyring", None)
    store = KeyringCredentialStore()
    for operation in (store.get, store.delete, lambda ref: store.set(ref, "fixture")):
        with pytest.raises(CredentialAccessError) as failure:
            operation("ref")
        assert failure.value.code == "unavailable"
