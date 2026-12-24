from __future__ import annotations

import pytest

from app.config import ConfigError, Settings, is_loopback_host, load_settings


def test_defaults_are_local_and_use_llama32():
    settings = load_settings({})
    assert settings.host == "127.0.0.1"
    assert settings.port == 5000
    assert settings.ollama_model == "llama3.2:latest"
    assert settings.github_token is None
    assert settings.resolved_database_url.startswith("sqlite:///")


def test_reads_github_token_with_gh_token_fallback():
    assert load_settings({"GITHUB_TOKEN": "ghp_primary"}).github_token == "ghp_primary"
    assert load_settings({"GH_TOKEN": "ghp_fallback"}).github_token == "ghp_fallback"
    assert load_settings({"GITHUB_TOKEN": "  "}).github_token is None


def test_token_is_not_exposed_in_repr():
    settings = load_settings({"GITHUB_TOKEN": "ghp_secretvalue123"})
    assert "ghp_secretvalue123" not in repr(settings)


@pytest.mark.parametrize("host", ["0.0.0.0", "192.168.1.10", "example.com"])
def test_rejects_non_loopback_bind_address(host):
    with pytest.raises(ConfigError, match="loopback"):
        load_settings({"FACTORY_HOST": host})


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost", "::1", "[::1]"])
def test_accepts_loopback_hosts(host):
    assert is_loopback_host(host)


def test_rejects_remote_ollama_unless_explicitly_allowed():
    with pytest.raises(ConfigError, match="OLLAMA_ALLOW_REMOTE"):
        load_settings({"OLLAMA_BASE_URL": "http://10.0.0.5:11434"})
    settings = load_settings({"OLLAMA_BASE_URL": "http://10.0.0.5:11434", "OLLAMA_ALLOW_REMOTE": "true"})
    assert settings.ollama_base_url == "http://10.0.0.5:11434"


def test_rejects_invalid_numbers_with_clear_messages():
    with pytest.raises(ConfigError, match="FACTORY_PORT must be an integer"):
        load_settings({"FACTORY_PORT": "abc"})
    with pytest.raises(ConfigError, match="between"):
        load_settings({"FACTORY_PORT": "70000"})


def test_queue_capacity_is_configurable_within_bounds():
    assert load_settings({}).queue_capacity == 50
    assert load_settings({"FACTORY_QUEUE_CAPACITY": "7"}).queue_capacity == 7
    with pytest.raises(ConfigError, match="FACTORY_QUEUE_CAPACITY"):
        load_settings({"FACTORY_QUEUE_CAPACITY": "0"})


def test_requires_https_for_github_api():
    with pytest.raises(ConfigError, match="https"):
        Settings(github_api_url="http://api.github.com").validate()


def test_validates_optional_ca_bundle_path(tmp_path):
    with pytest.raises(ConfigError, match="FACTORY_CA_BUNDLE"):
        load_settings({"FACTORY_CA_BUNDLE": str(tmp_path / "missing.pem")})
    bundle = tmp_path / "corp.pem"
    bundle.write_text("placeholder", encoding="utf-8")
    assert load_settings({"FACTORY_CA_BUNDLE": str(bundle)}).ca_bundle == bundle
