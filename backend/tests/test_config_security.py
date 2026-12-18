import pytest
from pydantic import ValidationError

from app.core.config import Settings


@pytest.fixture
def production_config():
    return {
        "_env_file": None,
        "secret_key": "j" * 32,
        "database_url": "postgresql+psycopg://db/test",
        "app_env": "production",
        "environment": None,
        "bootstrap_admin_enabled": False,
        "audit_enabled": True,
        "audit_ip_hmac_key": "á" * 16,
        "strict_evidence_validation": True,
    }


def test_settings_allows_default_secret_key_in_development():
    settings = Settings(
        database_url="postgresql+psycopg://logistica:change-me@db:5432/logistica_db",
        app_env="development",
        secret_key="change-me-in-production",
    )

    assert settings.secret_key == "change-me-in-production"
    assert settings.is_production_environment() is False


def test_settings_allows_default_secret_key_in_test():
    settings = Settings(
        database_url="postgresql+psycopg://logistica:change-me@db:5432/logistica_db",
        environment="test",
        secret_key="change-me-in-production",
    )

    assert settings.is_production_environment() is False


@pytest.mark.parametrize(
    ("field_name", "secret_key"),
    [
        ("app_env", ""),
        ("app_env", "change-me-in-production"),
        ("app_env", "short-secret-key"),
        ("environment", ""),
        ("environment", "change-me-in-production"),
        ("environment", "short-secret-key"),
    ],
)
def test_settings_rejects_weak_secret_key_in_production(production_config, field_name, secret_key):
    production_config.update(app_env="development", secret_key=secret_key)
    production_config[field_name] = "production"

    with pytest.raises(ValidationError, match="SECRET_KEY insegura para producción") as exc:
        Settings(**production_config)
    if secret_key:
        assert secret_key not in str(exc.value)


def test_settings_allows_secure_production(production_config):
    assert Settings(**production_config).is_production_environment()


@pytest.mark.parametrize(
    ("field_name", "value"),
    [
        ("bootstrap_admin_enabled", True),
        ("audit_enabled", False),
        ("audit_ip_hmac_key", None),
        ("audit_ip_hmac_key", " " * 32),
        ("audit_ip_hmac_key", "h" * 31),
        ("strict_evidence_validation", False),
    ],
)
def test_settings_rejects_insecure_production(production_config, field_name, value):
    production_config[field_name] = value
    with pytest.raises(ValidationError, match=field_name.upper()) as exc:
        Settings(**production_config)
    assert production_config["secret_key"] not in str(exc.value)
    assert "h" * 31 not in str(exc.value)


@pytest.mark.parametrize("profile", ["development", "test"])
def test_settings_allows_local_security_options(production_config, profile):
    production_config.update(
        app_env=profile,
        secret_key="local",
        bootstrap_admin_enabled=True,
        audit_enabled=False,
        audit_ip_hmac_key=None,
        strict_evidence_validation=False,
    )
    assert not Settings(**production_config).is_production_environment()
