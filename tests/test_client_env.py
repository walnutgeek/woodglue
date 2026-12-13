"""Tests for `woodglue.client.resolve_endpoint` and `resolve_token`: where a client finds its URL and token."""

from __future__ import annotations

from pathlib import Path
from textwrap import dedent

import pytest

from woodglue.access import resolve_roles
from woodglue.auth_store import ADMIN_USER_ID, AuthStore
from woodglue.cli_login import StoredToken, _save_credentials  # pyright: ignore[reportPrivateUsage]
from woodglue.client import WoodglueClient, resolve_endpoint, resolve_token


@pytest.fixture(autouse=True)
def clean_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for name in ("WOODGLUE_URL", "WOODGLUE_TOKEN", "WOODGLUE_DATA_DIR"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("WOODGLUE_CONFIG_DIR", str(tmp_path / "config"))


def make_data_dir(root: Path, *, yaml: str | None = None) -> tuple[Path, str]:
    """A data dir with one admin token, and optionally a `woodglue.yaml`."""
    data_dir = root / "data"
    data_dir.mkdir()
    if yaml is not None:
        (data_dir / "woodglue.yaml").write_text(yaml)
    store = AuthStore(data_dir / "auth.db", resolve_roles({}))
    store.ensure_admin_token()
    token = store.admin_tokens()[0]
    return data_dir, token


def test_env_url_and_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WOODGLUE_URL", "http://127.0.0.1:9000/")
    monkeypatch.setenv("WOODGLUE_TOKEN", "env-token")
    assert resolve_endpoint() == ("http://127.0.0.1:9000", "env-token")


def test_explicit_args_override_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WOODGLUE_URL", "http://127.0.0.1:9000")
    monkeypatch.setenv("WOODGLUE_TOKEN", "env-token")
    assert resolve_endpoint("http://h:1", "arg-token") == ("http://h:1", "arg-token")


def test_data_dir_env_gives_admin_token(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    data_dir, admin = make_data_dir(tmp_path)
    monkeypatch.setenv("WOODGLUE_URL", "http://127.0.0.1:9000")
    monkeypatch.setenv("WOODGLUE_DATA_DIR", str(data_dir))
    assert resolve_endpoint() == ("http://127.0.0.1:9000", admin)


def test_woodglue_token_overrides_admin_token(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    data_dir, _admin = make_data_dir(tmp_path)
    monkeypatch.setenv("WOODGLUE_URL", "http://127.0.0.1:9000")
    monkeypatch.setenv("WOODGLUE_DATA_DIR", str(data_dir))
    monkeypatch.setenv("WOODGLUE_TOKEN", "env-token")
    assert resolve_endpoint() == ("http://127.0.0.1:9000", "env-token")


def test_url_from_data_dir_config(tmp_path: Path) -> None:
    yaml = dedent("""
        host: 0.0.0.0
        port: 6543
        namespaces: {}
        """)
    data_dir, admin = make_data_dir(tmp_path, yaml=yaml)
    assert resolve_endpoint(data_dir=data_dir) == ("http://127.0.0.1:6543", admin)


def test_explicit_data_dir_overrides_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    data_dir, admin = make_data_dir(tmp_path, yaml="port: 6543\nnamespaces: {}\n")
    monkeypatch.setenv("WOODGLUE_DATA_DIR", str(tmp_path / "elsewhere"))
    assert resolve_endpoint(data_dir=data_dir) == ("http://127.0.0.1:6543", admin)


def test_stored_login_token_is_last_resort(monkeypatch: pytest.MonkeyPatch) -> None:
    _save_credentials({"https://wg.example.com": StoredToken(token="pat", token_id="t1")})
    monkeypatch.setenv("WOODGLUE_URL", "https://wg.example.com/")
    assert resolve_endpoint() == ("https://wg.example.com", "pat")


def test_no_url_anywhere_raises() -> None:
    with pytest.raises(ValueError, match="WOODGLUE_URL"):
        resolve_endpoint()


def test_several_admin_tokens_raise(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    data_dir, _admin = make_data_dir(tmp_path)
    AuthStore(data_dir / "auth.db", resolve_roles({})).create_token(ADMIN_USER_ID, "second")
    monkeypatch.setenv("WOODGLUE_URL", "http://127.0.0.1:9000")
    monkeypatch.setenv("WOODGLUE_DATA_DIR", str(data_dir))
    with pytest.raises(ValueError, match=r"2 admin tokens.*auth\.db.*WOODGLUE_TOKEN"):
        resolve_endpoint()
    # An explicit token never looks at the data dir.
    assert resolve_endpoint(token="t") == ("http://127.0.0.1:9000", "t")


async def test_admin_token_from_configured_auth_db(tmp_path: Path) -> None:
    """The constructor and `resolve_endpoint` both honor `storage.auth_db`."""
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    (data_dir / "woodglue.yaml").write_text("namespaces: {}\nstorage:\n  auth_db: keys/auth.db\n")
    (data_dir / "keys").mkdir()
    store = AuthStore(data_dir / "keys" / "auth.db", resolve_roles({}))
    store.ensure_admin_token()
    admin = store.admin_tokens()[0]

    assert resolve_token("http://h:1", data_dir=data_dir) == admin
    assert resolve_endpoint("http://h:1", data_dir=data_dir) == ("http://h:1", admin)
    client = WoodglueClient("http://h:1", data_dir=data_dir)
    assert client._token == admin  # pyright: ignore[reportPrivateUsage]
