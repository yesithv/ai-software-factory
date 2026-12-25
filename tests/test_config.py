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


def test_evidence_settings_have_documented_defaults_and_bounds():
    settings = load_settings({})
    assert (settings.evidence_search_terms, settings.evidence_max_retrieved, settings.evidence_max_candidates,
            settings.evidence_excerpt_chars, settings.evidence_cache_ttl_s) == (6, 30, 8, 600, 600)
    assert settings.github_search_max_per_minute is None
    assert load_settings({"GITHUB_SEARCH_MAX_PER_MINUTE": "5"}).github_search_max_per_minute == 5
    with pytest.raises(ConfigError, match="EVIDENCE_SEARCH_TERMS"):
        load_settings({"EVIDENCE_SEARCH_TERMS": "7"})  # GitHub allows at most five OR operators
    with pytest.raises(ConfigError, match="GITHUB_SEARCH_MAX_PER_MINUTE"):
        load_settings({"GITHUB_SEARCH_MAX_PER_MINUTE": "31"})
    with pytest.raises(ConfigError, match="EVIDENCE_MAX_CANDIDATES cannot be larger"):
        load_settings({"EVIDENCE_MAX_RETRIEVED": "5", "EVIDENCE_MAX_CANDIDATES": "8"})


def test_approver_login_defaults_to_the_owner_and_must_be_a_github_user_name():
    assert load_settings({}).approver_login == "yesithv"
    assert load_settings({"FACTORY_APPROVER_LOGIN": "@Other-User"}).approver_login == "Other-User"
    for invalid in ("two words", "bot[bot]", "-dash", "a" * 40):
        with pytest.raises(ConfigError, match="FACTORY_APPROVER_LOGIN"):
            load_settings({"FACTORY_APPROVER_LOGIN": invalid})
